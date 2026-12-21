import { cancellable, checkSize, failure, ManifestError } from "./events.js";

export type Decoder = (data: Uint8Array, expected: number) => Uint8Array | Promise<Uint8Array>;
export type Zstd = "auto" | "fallback" | Decoder;

// GAME 正文可有多个 Zstd 帧和尾部跳过帧。按 RFC 8878 §3.1 切帧后再交给
// 宿主，避免不同解码器在第一帧后停止，也在解码器按帧头分配窗口之前限定大小。
function* frames(data: Uint8Array, expected: number) {
  const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
  let pos = 0;
  while (pos < data.length) {
    const start = pos;
    const magic = view.getUint32(pos, true);
    if (magic >= 0x184d2a50 && magic <= 0x184d2a5f) {
      pos += 8 + view.getUint32(pos + 4, true);
      if (pos > data.length) throw new RangeError();
      continue;
    }
    pos += 4;
    const descriptor = view.getUint8(pos++);
    const single = (descriptor & 32) !== 0;
    if (magic !== 0xfd2fb528 || descriptor & 8) throw new RangeError();
    if (!single) {
      const window = view.getUint8(pos++);
      const size = 2 ** (10 + (window >> 3)) * (1 + (window & 7) / 8);
      if (size > Math.max(expected, 8 * 1024 * 1024)) throw new RangeError();
    }
    const dictFlag = descriptor & 3;
    pos += dictFlag === 3 ? 4 : dictFlag;
    const sizeFlag = descriptor >> 6;
    const width = sizeFlag ? 1 << sizeFlag : Number(single);
    let size = 0;
    for (let i = width - 1; i >= 0; --i) size = size * 256 + view.getUint8(pos + i);
    if (width === 2) size += 256;
    if (!Number.isSafeInteger(size)) throw new RangeError();
    pos += width;
    for (;;) {
      const block = view.getUint16(pos, true) | (view.getUint8(pos + 2) << 16);
      const type = (block >> 1) & 3;
      const bytes = block >> 3;
      if (type === 3 || bytes > 131072) throw new RangeError();
      pos += 3 + (type === 1 ? 1 : bytes);
      if (block & 1) break;
    }
    pos += descriptor & 4;
    if (pos > data.length) throw new RangeError();
    yield { bytes: data.subarray(start, pos), size: width ? size : undefined };
  }
}

function nativeDecoder(): DecompressionStream | undefined {
  if (typeof DecompressionStream === "undefined") return;
  try {
    return new DecompressionStream("zstd" as CompressionFormat);
  } catch (error) {
    if (!(error instanceof TypeError)) throw error;
    return undefined;
  }
}

/** 对三种解码路径使用相同的展开长度检查，核心已限制主体和单片最大长度。 */
export async function decompressInto(
  data: Uint8Array, result: Uint8Array<ArrayBuffer>, zstd: Zstd = "auto", signal?: AbortSignal,
): Promise<void> {
  try {
    const expected = result.byteLength;
    let offset = 0;
    function write(bytes: Uint8Array) {
      const end = offset + bytes.byteLength;
      if (end > expected) checkSize(end, expected);
      result.set(bytes, offset);
      offset = end;
    }

    for (const { bytes, size } of frames(data, expected)) {
      if (signal?.aborted) throw new ManifestError("cancelled", "decompress");
      if (size !== undefined && offset + size > expected) checkSize(offset + size, expected);
      const start = offset;
      const decoder = zstd === "auto" ? nativeDecoder() : undefined;
      if (typeof zstd === "function") {
        write(await cancellable(zstd(bytes, size ?? expected - start), signal, "decompress"));
      } else if (decoder) {
        const input = new ReadableStream({
          start(controller) {
            controller.enqueue(bytes);
            controller.close();
          },
        });
        const output = input.pipeThrough(decoder, { signal });
        for await (const chunk of output) write(chunk);
      } else {
        const { decode } = await import("./zstd.js");
        decode(bytes, write);
      }
      if (size !== undefined) checkSize(offset - start, size);
    }
    checkSize(offset, expected);
  } catch (error) {
    if (signal?.aborted) throw new ManifestError("cancelled", "decompress");
    throw failure(error, {}, "decompression_failed", "decompress", true);
  }
}

function low64(buffer: ArrayBuffer): bigint {
  return new DataView(buffer).getBigUint64(0, true);
}

/** 使用 RMAN 约定的摘要截取与 HKDF 轮次，仅为当前清单加载所需算法。 */
export async function hash(data: Uint8Array<ArrayBuffer>, type: number): Promise<bigint> {
  if (type === 4) return (await import("./blake3.js")).digest(data);
  const crypto = globalThis.crypto?.subtle;
  if (!crypto) throw new ManifestError("crypto_unavailable", "verify");
  if (type === 1 || type === 2) {
    return low64(await crypto.digest(type === 1 ? "SHA-512" : "SHA-256", data));
  }
  if (type !== 3) throw new ManifestError("unsupported_hash", "verify");
  const prk = await crypto.digest("SHA-256", data);
  const key = await crypto.importKey("raw", prk, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  let buffer = new Uint8Array([0, 0, 0, 1]).buffer;
  let id = 0n;
  for (let round = 0; round < 32; ++round) {
    buffer = await crypto.sign("HMAC", key, buffer);
    id ^= low64(buffer);
  }
  return id;
}
