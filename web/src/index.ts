import {
  Core, type FileInfo, type FileSpan, type ReadBatch, type ReadBudget, type ReadPlan, type Span, type WasmSource,
} from "./core.js";
import { cancellable, diagnostics, failure, ManifestError, operationId, type Context } from "./events.js";
import { Reader, type ReadOptions, type ReaderOptions, type Stats } from "./reader.js";
import { checkRead } from "./source.js";

export { ManifestError } from "./events.js";
export { fetchBundles, localBundles } from "./source.js";
export type { Decoder, Zstd } from "./codec.js";
export type { Chunk, FileInfo, FileSpan, Part, ReadBatch, ReadBudget, ReadPlan, Span, Transfer, WasmSource } from "./core.js";
export type { Context, Diagnostic, FailureContext, Listeners, Progress } from "./events.js";
export type { ReadOptions, ReaderOptions, Stats } from "./reader.js";
export type { RetryCode, RetryOptions } from "./retry.js";
export type { BundleRequest, BundleSource, FetchOptions } from "./source.js";

declare const __RMAN_BUILD__: { version: string; wasmSha256: string; profile: string };
/** 与当前宿主一起构建的 Wasm 摘要和配置，便于对照调试材料。 */
export const build = Object.freeze(__RMAN_BUILD__);

export interface OpenOptions extends ReaderOptions, ReadOptions {
  wasm?: WasmSource;
  expectedId?: bigint;
}

export interface Query {
  language?: string;
  pattern?: RegExp;
}

export interface Summary {
  readonly id: bigint;
  readonly version: string;
  readonly fileCount: number;
  readonly bundleCount: number;
  readonly chunkCount: number;
  readonly referenceCount: number;
  readonly uniqueChunkCount: number;
  readonly manifestBytes: bigint;
}

export interface RangeFile {
  readonly info: FileInfo;
  readonly name: string;
  readonly size: bigint;
  /** 只生成计划，不会触发网络或读取 Bundle。 */
  plan(ranges: readonly Span[], options?: Pick<ReadOptions, "operationId">): ReadPlan;
  planBatches(ranges: readonly Span[], budget?: ReadBudget): ReadBatch[];
  readAt(offset: bigint, length: bigint, options?: ReadOptions): Promise<Uint8Array<ArrayBuffer>>;
  readMany(ranges: readonly Span[], options?: ReadOptions): Promise<Uint8Array<ArrayBuffer>[]>;
  prefetch(ranges: readonly Span[], options?: ReadOptions): Promise<void>;
  close(): void;
}

interface Session {
  core: Core;
  reader: Reader;
}

function checkOpen(signal?: AbortSignal) {
  if (signal?.aborted) throw new ManifestError("cancelled", "open");
}

/** 一个固定版本的只读 RMAN 索引。关闭后作废所有从该清单打开的文件。 */
export class Manifest {
  #session?: Session;

  private constructor(readonly summary: Summary, session: Session) {
    this.#session = session;
  }

  static async open(raw: Uint8Array, options: OpenOptions = {}): Promise<Manifest> {
    const context: Context = { operationId: operationId(options.operationId) };
    const diagnostic = diagnostics(options.onDiagnostic, options.diagnosticLevel);
    const start = performance.now();
    let stage = "open";
    try {
      checkOpen(options.signal);
      const core = await cancellable(Core.create(options.wasm, options.readGapBytes), options.signal, "open");
      checkOpen(options.signal);
      stage = "header";
      const header = core.header(raw);
      context.manifestId = header.id;
      if (options.expectedId !== undefined && options.expectedId !== header.id) {
        throw new ManifestError("version_mismatch", "open", {
          expected: options.expectedId, actual: header.id,
        });
      }
      if (diagnostic?.debug) diagnostic({
        ...context, component: "core", stage: "header", event: "header", level: "debug",
        bytes: BigInt(raw.byteLength), elapsedMs: performance.now() - start,
      });
      checkOpen(options.signal);
      const reader = new Reader(header.id, core, options, diagnostic);
      const compressed = raw.subarray(header.offset, header.offset + header.compressedSize);
      checkRead(BigInt(compressed.byteLength), BigInt(header.compressedSize));
      stage = "parse";
      const counts = await core.parse(compressed, header.size, options.zstd, options.signal);
      checkOpen(options.signal);
      diagnostic?.({
        ...context, component: "core", stage: "index", event: "opened", level: "info",
        bytes: BigInt(header.size), elapsedMs: performance.now() - start,
      });
      checkOpen(options.signal);
      const summary = Object.freeze({
        ...counts, id: header.id, version: header.version, manifestBytes: BigInt(raw.byteLength),
      });
      return new Manifest(summary, { core, reader });
    } catch (cause) {
      const error = failure(cause, context, "open_failed", stage);
      diagnostic?.({
        ...error, component: "core", level: error.code === "cancelled" ? "info" : "error",
        event: "open_failed", elapsedMs: performance.now() - start,
      });
      throw error;
    }
  }

  get id(): bigint {
    return this.summary.id;
  }

  get stats(): Stats & { wasmMemoryBytes: number } {
    const { core, reader } = this.#current();
    return { ...reader.stats, wasmMemoryBytes: core.memoryBytes };
  }

  #current(): Session {
    if (!this.#session) throw new ManifestError("closed", "read", { manifestId: this.id });
    return this.#session;
  }

  #query<T>(lookup: (core: Core) => T): T {
    const { core } = this.#current();
    try {
      return lookup(core);
    } catch (cause) {
      throw failure(cause, { manifestId: this.id }, "query_failed", "index");
    }
  }

  find(name: string): FileInfo | undefined {
    return this.#query((core) => {
      const index = core.lookup(name);
      return index < 0 ? undefined : core.file(index);
    });
  }

  /** 按清单顺序惰性查询，文件内容和引用表都留在索引内。 */
  *files(query: Query = {}): IterableIterator<FileInfo> {
    const language = query.language?.toLowerCase();
    const pattern = query.pattern && new RegExp(query.pattern);
    for (let i = 0; i < this.summary.fileCount; ++i) {
      const file = this.#query((core) => core.file(i));
      if (language !== undefined && !file.flags.some((flag) => flag.toLowerCase() === language)) continue;
      if (pattern) {
        pattern.lastIndex = 0;
        if (!pattern.test(file.name)) continue;
      }
      yield file;
    }
  }

  /** 按请求顺序跨文件分批，保留重复请求的位置。只查当前清单，不读取 Bundle。 */
  planBatches(requests: readonly FileSpan[], budget?: ReadBudget): ReadBatch[] {
    return this.#query((core) => {
      // 路径查询也使用 Wasm 输入缓冲区，须先完成全部查询再写入区间。
      const files = new Map<string, number>();
      const indices = requests.map(({ path }) => {
        let index = files.get(path);
        if (index === undefined) {
          if (typeof path !== "string") throw new ManifestError("file_not_found", "plan");
          index = core.lookup(path);
          if (index < 0) throw new ManifestError("file_not_found", "plan");
          files.set(path, index);
        }
        return index;
      });
      return core.planBatches(indices, requests, budget);
    });
  }

  openFile(name: string): RangeFile {
    return this.#query((core) => {
      const index = core.lookup(name);
      if (index < 0) throw new ManifestError("file_not_found", "read");
      return new FileSource(this.id, index, Object.freeze(core.file(index)), () => this.#session);
    });
  }

  close(): void {
    const session = this.#session;
    this.#session = undefined;
    session?.reader.close();
  }
}

class FileSource implements RangeFile {
  private readonly owner = Symbol();
  readonly #session: () => Session | undefined;
  private closed = false;

  constructor(
    private readonly manifestId: bigint,
    private readonly index: number,
    readonly info: FileInfo,
    session: () => Session | undefined,
  ) {
    this.#session = session;
  }

  get name(): string { return this.info.name; }
  get size(): bigint { return this.info.size; }

  private context(ranges: readonly Span[], id?: string): Context {
    const first = ranges.length === 1 ? ranges[0] : undefined;
    return {
      manifestId: this.manifestId, fileId: this.info.id, fileIndex: this.index, operationId: operationId(id),
      fileOffset: first?.offset, fileLength: first?.length,
    };
  }

  private current(context: Context): Session {
    const session = this.#session();
    if (this.closed || !session) throw new ManifestError("closed", "read", context);
    return session;
  }

  private prepare(ranges: readonly Span[], context: Context) {
    const { core, reader } = this.current(context);
    try {
      const plan = core.plan(this.index, ranges);
      if (reader.diagnostic?.debug) {
        for (const [rangeIndex, span] of ranges.entries()) {
          this.current(context);
          reader.diagnostic({
            ...context, rangeIndex, fileOffset: span.offset, fileLength: span.length,
            component: "core", stage: "plan", level: "debug", event: "range", hashType: plan.hashType,
          });
        }
      }
      return plan;
    } catch (cause) {
      const error = failure(cause, context, "plan_failed", "plan");
      if (this.#session() && !this.closed) {
        reader.diagnostic?.({ ...error, component: "core", level: "error", event: "plan_failed" });
      }
      throw error;
    }
  }

  plan(ranges: readonly Span[], options?: Pick<ReadOptions, "operationId">): ReadPlan {
    const context = this.context(ranges, options?.operationId);
    const { hashType, parts, unique } = this.prepare(ranges, context);
    const chunks = [...unique.values()];
    const transfers = this.current(context).core.transfers(chunks);
    const compressedBytes = chunks.reduce((sum, chunk) => sum + chunk.compressedSize, 0n);
    const transferBytes = transfers.reduce((sum, transfer) => sum + transfer.length, 0n);
    return { hashType, parts, transfers, compressedBytes, transferBytes };
  }

  planBatches(ranges: readonly Span[], budget?: ReadBudget): ReadBatch[] {
    const context = this.context(ranges);
    const { core } = this.current(context);
    try {
      return core.planBatches(this.index, ranges, budget);
    } catch (cause) {
      throw failure(cause, context, "plan_failed", "plan");
    }
  }

  private async read(ranges: readonly Span[], prefetch: boolean, options?: ReadOptions) {
    // 调用方和诊断订阅者可以随时修改原始数组，规划和异步交付必须使用同一份边界。
    const spans = ranges.map(({ offset, length }) => ({ offset, length }));
    const context = this.context(spans, options?.operationId);
    if (options?.signal?.aborted) throw new ManifestError("cancelled", "read", context);
    const plan = this.prepare(spans, context);
    const { reader } = this.current(context);
    return reader.read(this.owner, context, plan, spans, prefetch, options?.signal);
  }

  async readAt(offset: bigint, length: bigint, options?: ReadOptions): Promise<Uint8Array<ArrayBuffer>> {
    return (await this.readMany([{ offset, length }], options))[0]!;
  }

  readMany(ranges: readonly Span[], options?: ReadOptions): Promise<Uint8Array<ArrayBuffer>[]> {
    return this.read(ranges, false, options);
  }

  async prefetch(ranges: readonly Span[], options?: ReadOptions): Promise<void> {
    await this.read(ranges, true, options);
  }

  close(): void {
    this.closed = true;
    this.#session()?.reader.close(this.owner);
  }
}

/** 为需要异步续读的格式库批量取回原始文件区间，保留每次查询的请求标识。 */
export async function readRequests<Id>(
  file: Pick<RangeFile, "readMany">,
  requests: readonly (Span & { readonly id: Id })[],
  options?: ReadOptions,
): Promise<{ id: Id; bytes: Uint8Array<ArrayBuffer> }[]> {
  const ids = requests.map(({ id }) => id);
  // 标识属于调用方，可能是 Symbol 或其他不能跨线程传输的对象。
  const values = await file.readMany(requests.map(({ offset, length }) => ({ offset, length })), options);
  return ids.map((id, i) => ({ id, bytes: values[i]! }));
}
