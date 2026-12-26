import { decompressInto, type Zstd } from "./codec.js";
import { integerOption, ManifestError } from "./events.js";

export interface FileInfo {
  readonly id: bigint;
  readonly name: string;
  readonly size: bigint;
  readonly link?: string;
  readonly flags: readonly string[];
  readonly parameterIndex?: number;
  readonly hashType?: number;
  readonly chunkCount: number;
}

export interface Span {
  readonly offset: bigint;
  readonly length: bigint;
}

export interface FileSpan extends Span {
  readonly path: string;
}

/** 未指定的维度不限制批次，0 是有效的字节上限。 */
export interface ReadBudget {
  readonly maxLogicalBytes?: bigint;
  readonly maxExpandedBytes?: bigint;
  /** 只约束去重后的目标分片，不含物理间隙。 */
  readonly maxCompressedBytes?: bigint;
}

/** 原请求的半开下标区间 [start, end)，各批独立按冷缓存估算。 */
export interface ReadBatch {
  readonly start: number;
  readonly end: number;
  readonly logicalBytes: bigint;
  readonly expandedBytes: bigint;
  readonly compressedBytes: bigint;
  /** 含间隙，不含重试。跨文件共享的分片归首次用到它的文件。 */
  readonly transferBytes: bigint;
  readonly oversized: boolean;
}

export interface Chunk {
  /** 物理记录序号，只在本次打开的清单中有效。 */
  readonly index: number;
  readonly id: bigint;
  readonly bundleId: bigint;
  readonly offset: bigint;
  readonly compressedSize: bigint;
  readonly size: bigint;
}

export interface Part extends Span {
  readonly request: number;
  readonly output: bigint;
  readonly chunk: Chunk;
}

export interface Transfer extends Span {
  readonly bundleId: bigint;
  readonly chunks: readonly Chunk[];
}

export interface ReadPlan {
  readonly hashType: number;
  readonly parts: readonly Part[];
  readonly transfers: readonly Transfer[];
  /** 冷缓存下去重的目标分片压缩字节数，不含间隙。 */
  readonly compressedBytes: bigint;
  /** 冷缓存下计划传输的字节数，含间隙，不含重试。 */
  readonly transferBytes: bigint;
}

export type WasmSource = WebAssembly.Module | Uint8Array;

interface Wasm {
  memory: WebAssembly.Memory;
  reserve(length: number): number;
  output(): number;
  header(length: number): number;
  parse(): number;
  lookup(): number;
  file(index: number): number;
  plan(index: number): number;
  plan_batches(logical: bigint, expanded: bigint, compressed: bigint, gapBytes: number): number;
  transfer_ends(gapBytes: number): number;
  verify(index: number, actual: bigint): number;
}

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true });
let defaultModule: Promise<WebAssembly.Module> | undefined;

async function compile(): Promise<WebAssembly.Module> {
  try {
    const response = await fetch(new URL("./rman.wasm", import.meta.url));
    if (!response.ok) throw new ManifestError("wasm_unavailable", "open");
    return await WebAssembly.compile(await response.arrayBuffer());
  } catch (error) {
    defaultModule = undefined;
    throw error;
  }
}

const MAX_U64 = 0xffff_ffff_ffff_ffffn;

function checkU64(value: bigint): void {
  if (typeof value !== "bigint" || value < 0n) throw new ManifestError("invalid_range", "plan");
  if (value > MAX_U64) throw new ManifestError("overflow", "plan");
}

/** 一个实例只处理一个清单。每次内存增长后重新取视图，调用之间不保留 Wasm 借用。 */
export class Core {
  private constructor(private readonly wasm: Wasm, private readonly gapBytes: number) {}

  static async create(source?: WasmSource, readGapBytes = 0): Promise<Core> {
    const gapBytes = integerOption(readGapBytes, 0, 32 << 10);
    const module = source instanceof Uint8Array
      ? await WebAssembly.compile(new Uint8Array(source))
      : source ?? await (defaultModule ??= compile());
    const instance = await WebAssembly.instantiate(module);
    const wasm = instance.exports;
    const methods = ["reserve", "output", "header", "parse", "lookup", "file", "plan", "plan_batches", "transfer_ends", "verify"];
    if (!(wasm.memory instanceof WebAssembly.Memory) || methods.some((name) => typeof wasm[name] !== "function")) {
      throw new ManifestError("abi_mismatch", "open");
    }
    return new Core(wasm as unknown as Wasm, gapBytes);
  }

  get memoryBytes(): number {
    return this.wasm.memory.buffer.byteLength;
  }

  private input(length: number): Uint8Array<ArrayBuffer> {
    if (length > 0xffff_ffff) throw new ManifestError("overflow", "plan");
    const address = this.wasm.reserve(length) >>> 0;
    if (!address) throw new ManifestError("allocation_failed", "plan");
    return new Uint8Array(this.wasm.memory.buffer, address, length);
  }

  private result(status: number) {
    if (status < -1) throw new ManifestError("abi_mismatch", "open");
    const memory = this.wasm.memory.buffer;
    const view = new DataView(memory, this.wasm.output() >>> 0);
    const word = (i: number) => view.getBigUint64(i * 8, true);
    const number = (i: number) => Number(word(i));
    const string = (i: number) => decoder.decode(new Uint8Array(
      memory, view.getUint32(i * 8, true), view.getUint32(i * 8 + 4, true),
    ));

    if (status === -1) {
      const mask = number(2);
      throw new ManifestError(string(0), string(1), {
        ...(mask & 2 ? { expected: word(3) } : {}),
        ...(mask & 4 ? { actual: word(4) } : {}),
        ...(mask & 8 ? { chunkId: word(5) } : {}),
        ...(mask & 16 ? { bundleId: word(6) } : {}),
        ...(mask & 32 ? { fileIndex: number(7) } : {}),
      }, !!(mask & 1));
    }
    return { word, number, string };
  }

  header(raw: Uint8Array) {
    if (raw.length > 0xffff_ffff) throw new ManifestError("overflow", "header");
    // 只有 28 字节的固定头部需要进入 Wasm，压缩正文直接由宿主解压。
    const prefix = raw.subarray(0, 28);
    this.input(prefix.length).set(prefix);
    const { word, number } = this.result(this.wasm.header(raw.length));
    return {
      id: word(0), version: "2." + number(1), offset: number(2),
      compressedSize: number(3), size: number(4),
    };
  }

  async parse(data: Uint8Array, size: number, zstd?: Zstd, signal?: AbortSignal) {
    // 建索引之前此实例尚未对外可见。直接逐块写入 Wasm，避免额外保存一份展开清单。
    await decompressInto(data, this.input(size), zstd, signal);
    if (signal?.aborted) throw new ManifestError("cancelled", "open");
    const { number } = this.result(this.wasm.parse());
    return {
      fileCount: number(0), bundleCount: number(1), chunkCount: number(2), referenceCount: number(3),
      uniqueChunkCount: number(4),
    };
  }

  lookup(name: string): number {
    const bytes = encoder.encode(name);
    this.input(bytes.length).set(bytes);
    return this.wasm.lookup();
  }

  file(index: number): FileInfo {
    const count = this.wasm.file(index);
    const { word, number, string } = this.result(count);
    return {
      id: word(0), size: word(1), name: string(2), link: word(3) ? string(3) : undefined,
      parameterIndex: word(4) ? number(4) - 1 : undefined, hashType: number(5) || undefined,
      chunkCount: number(6), flags: Array.from({ length: count }, (_, i) => string(7 + i)),
    };
  }

  plan(index: number, ranges: readonly Span[]) {
    const bytes = this.input(ranges.length * 16);
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    for (const [i, { offset, length }] of ranges.entries()) {
      checkU64(offset);
      checkU64(length);
      view.setBigUint64(i * 16, offset, true);
      view.setBigUint64(i * 16 + 8, length, true);
    }
    const count = this.wasm.plan(index);
    const { number, word } = this.result(count);
    const parts: Part[] = [];
    const unique = new Map<bigint, Chunk>();
    for (let i = 0; i < count; ++i) {
      const row = 1 + i * 10;
      const id = word(row + 4);
      let chunk = unique.get(id);
      if (!chunk) {
        chunk = {
          id, bundleId: word(row + 5), offset: word(row + 6),
          compressedSize: word(row + 7), size: word(row + 8), index: number(row + 9),
        };
        unique.set(id, chunk);
      }
      parts.push({
        request: number(row), output: word(row + 1), offset: word(row + 2), length: word(row + 3), chunk,
      });
    }
    return { hashType: number(0), parts, unique };
  }

  planBatches(
    indices: number | readonly number[], ranges: readonly Span[], budget: ReadBudget = {},
  ): ReadBatch[] {
    const { maxLogicalBytes = MAX_U64, maxExpandedBytes = MAX_U64, maxCompressedBytes = MAX_U64 } = budget;
    for (const limit of [maxLogicalBytes, maxExpandedBytes, maxCompressedBytes]) {
      if (typeof limit !== "bigint" || limit < 0n || limit > MAX_U64) throw new ManifestError("invalid_option", "plan");
    }
    const bytes = this.input(ranges.length * 20);
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    for (const [i, { offset, length }] of ranges.entries()) {
      checkU64(offset);
      checkU64(length);
      view.setUint32(i * 20, typeof indices === "number" ? indices : indices[i]!, true);
      view.setBigUint64(i * 20 + 4, offset, true);
      view.setBigUint64(i * 20 + 12, length, true);
    }
    const count = this.wasm.plan_batches(maxLogicalBytes, maxExpandedBytes, maxCompressedBytes, this.gapBytes);
    const { number, word } = this.result(count);
    return Array.from({ length: count }, (_, i) => {
      const row = i * 7;
      return {
        start: number(row), end: number(row + 1), logicalBytes: word(row + 2), expandedBytes: word(row + 3),
        compressedBytes: word(row + 4), transferBytes: word(row + 5), oversized: !!word(row + 6),
      };
    });
  }

  /** 冷缓存估算与实际缺片共用分段规则。只把待取的分片序号送回索引。 */
  transfers(chunks: Chunk[]): Transfer[] {
    if (!chunks.length) return [];
    if (chunks.length === 1) {
      const { bundleId, offset, compressedSize: length } = chunks[0]!;
      return [{ bundleId, offset, length, chunks }];
    }
    chunks.sort((a, b) => a.bundleId === b.bundleId
      ? Number(a.offset - b.offset) : a.bundleId < b.bundleId ? -1 : 1);
    const bytes = this.input(chunks.length * 4);
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    chunks.forEach((chunk, i) => view.setUint32(i * 4, chunk.index, true));
    const count = this.wasm.transfer_ends(this.gapBytes);
    const { number } = this.result(count);
    const jobs: Transfer[] = [];
    let start = 0;
    for (let i = 0; i < count; ++i) {
      const end = number(i);
      const { bundleId, offset } = chunks[start]!;
      const last = chunks[end - 1]!;
      const length = last.offset + last.compressedSize - offset;
      jobs.push({ bundleId, offset, length, chunks: chunks.slice(start, end) });
      start = end;
    }
    return jobs;
  }

  verify(index: number, actual: bigint): void {
    const status = this.wasm.verify(index, actual);
    if (status !== 0) this.result(status);
  }
}
