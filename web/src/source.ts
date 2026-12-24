import type { Span } from "./core.js";
import { failure, ManifestError } from "./events.js";

export interface BundleRequest extends Span {
  readonly manifestId: bigint;
  readonly bundleId: bigint;
  readonly requestId: number;
  /** 从 1 开始，同一物理请求重试时编号递增。 */
  readonly attempt: number;
  readonly signal: AbortSignal;
}

/** 返回请求的精确压缩字节。所有来源都必须再经解压、长度检查和内容校验。 */
export type BundleSource = (request: BundleRequest) => Uint8Array | Promise<Uint8Array>;

export interface FetchOptions {
  /** 仅当 CORS 隐藏 Content-Range 时允许依赖长度和分片内容校验。 */
  rangeCheck?: "strict" | "content";
  fetch?: typeof globalThis.fetch;
}

export function checkRead(actual: bigint, expected: bigint): void {
  if (actual !== expected) {
    throw new ManifestError("short_read", "fetch", { expected, actual }, true);
  }
}

function retryAfter(value: string | null): number | undefined {
  if (!value) return;
  if (/^\d+$/.test(value)) return Math.min(Number(value) * 1000, Number.MAX_SAFE_INTEGER);
  // Date.parse 也接受小数等非 HTTP 日期，不能把无效秒数当成日期。
  if (!/^[a-z]{3,9}[ ,]/i.test(value)) return;
  const time = Date.parse(value);
  if (Number.isFinite(time)) return Math.max(0, time - Date.now());
}

function checkHeaders(response: Response, request: BundleRequest, allowHidden: boolean) {
  if (response.status !== 206) {
    const status = response.status;
    const retryAfterMs = retryAfter(response.headers.get("Retry-After"));
    throw new ManifestError(status === 200 ? "range_ignored" : "http_status", "fetch", {
      expected: 206n, actual: BigInt(status),
      ...(retryAfterMs === undefined ? {} : { retryAfterMs }),
    }, true);
  }
  const range = response.headers.get("Content-Range");
  if (range === null && !allowHidden) {
    throw new ManifestError("range_unavailable", "fetch", {}, true);
  }
  if (range !== null) {
    const parts = /^bytes (\d+)-(\d+)\/(\d+|\*)$/i.exec(range);
    const end = request.offset + request.length - 1n;
    if (!parts || BigInt(parts[1]!) !== request.offset) {
      throw new ManifestError("range_mismatch", "fetch", {
        expected: request.offset, ...(parts ? { actual: BigInt(parts[1]!) } : {}),
      }, true);
    }
    if (BigInt(parts[2]!) !== end) {
      throw new ManifestError("range_mismatch", "fetch", { expected: end, actual: BigInt(parts[2]!) }, true);
    }
    if (parts[3] !== "*" && BigInt(parts[3]!) <= end) {
      throw new ManifestError("range_mismatch", "fetch", { expected: end + 1n, actual: BigInt(parts[3]!) }, true);
    }
  }
  const encoding = response.headers.get("Content-Encoding");
  if (encoding !== null && encoding.toLowerCase() !== "identity") {
    throw new ManifestError("unexpected_encoding", "fetch", {}, true);
  }
  const size = response.headers.get("Content-Length");
  if (size !== null) {
    if (!/^\d+$/.test(size)) throw new ManifestError("invalid_length", "fetch", {}, true);
    checkRead(BigInt(size), request.length);
  }
}

/** 单段 HTTP Range 源。状态或范围不符时在响应头阶段取消正文，不退回整包。 */
export function fetchBundles(
  bases: string | URL | readonly (string | URL)[], options: FetchOptions = {},
): BundleSource {
  const urls = (Array.isArray(bases) ? bases : [bases]).map((base) => {
    try {
      const url = new URL(base, globalThis.location?.href);
      if (!/^https?:$/.test(url.protocol)) throw new TypeError();
      if (!url.pathname.endsWith("/")) url.pathname += "/";
      return url;
    } catch {
      throw new ManifestError("invalid_url", "open");
    }
  });
  if (!urls.length) throw new ManifestError("invalid_url", "open");
  const send = options.fetch ?? globalThis.fetch;
  const allowHidden = options.rangeCheck === "content";
  return async (request) => {
    const { offset, length, bundleId, signal, attempt } = request;
    const url = new URL(urls[(attempt - 1) % urls.length]!);
    url.pathname += bundleId.toString(16).padStart(16, "0").toUpperCase() + ".bundle";
    try {
      const response = await send(url, {
        headers: { Range: `bytes=${offset}-${offset + length - 1n}` },
        signal, credentials: "omit",
      });
      try {
        checkHeaders(response, request, allowHidden);
      } catch (error) {
        void response.body?.cancel().catch(() => {});
        throw error;
      }

      const bytes = new Uint8Array(Number(length));
      let position = 0;
      if (response.body) {
        for await (const block of response.body) {
          const next = position + block.byteLength;
          if (next > bytes.length) checkRead(BigInt(next), length);
          bytes.set(block, position);
          position = next;
        }
      }
      checkRead(BigInt(position), length);
      return bytes;
    } catch (error) {
      if (signal.aborted) throw new ManifestError("cancelled", "fetch");
      throw failure(error, {}, "network_error", "fetch", true);
    }
  };
}

type LocalData = Blob | Uint8Array | undefined;

/** 从本地 File、Blob 或内存 Bundle 精确读取，调用者负责选择对应版本的数据。 */
export function localBundles(
  get: (bundleId: bigint, manifestId: bigint) => LocalData | Promise<LocalData>,
): BundleSource {
  return async ({ bundleId, manifestId, offset, length, signal }) => {
    const source = await get(bundleId, manifestId);
    if (signal.aborted) throw new ManifestError("cancelled", "fetch");
    if (!source) throw new ManifestError("bundle_not_found", "fetch");
    const size = BigInt(source instanceof Uint8Array ? source.byteLength : source.size);
    const end = offset + length;
    if (end > size) {
      throw new ManifestError("short_read", "fetch", {
        expected: length, actual: offset > size ? 0n : size - offset, outOfBounds: true,
      }, true);
    }
    // 先用 u64 检查边界，确认落在宿主可表示的本地对象内再转为 number。
    const from = Number(offset);
    const to = Number(end);
    return source instanceof Uint8Array
      ? source.subarray(from, to)
      : new Uint8Array(await source.slice(from, to).arrayBuffer());
  };
}
