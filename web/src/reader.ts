import { decompressInto, hash, type Zstd } from "./codec.js";
import { transfers, type Chunk, type Core, type Part, type ReadPlan, type Span, type Transfer } from "./core.js";
import {
  cancellable, failure, listener, ManifestError, type Context, type Diagnostic, type diagnostics, type Listeners,
  type Progress,
} from "./events.js";
import { checkRead, type BundleSource } from "./source.js";

export interface ReaderOptions extends Listeners {
  diagnosticLevel?: Diagnostic["level"];
  source?: BundleSource;
  zstd?: Zstd;
  cacheBytes?: number;
  concurrency?: number;
  attempts?: number;
  timeoutMs?: number;
}

export interface ReadOptions {
  signal?: AbortSignal;
  operationId?: string;
}

export interface Stats {
  logicalBytes: bigint;
  bundleRequests: number;
  bundleBytes: bigint;
  expandedBytes: bigint;
  cacheHits: number;
  cacheBytes: number;
  sharedRequests: number;
}

type Output = Uint8Array<ArrayBuffer>[];

interface Operation {
  owner: symbol;
  context: Context;
  ranges: readonly Span[];
  progress: Progress;
  output: Output;
  wanted: Map<bigint, Part[]>;
  pending: Set<Flight>;
  prefetch: boolean;
  unsubscribe(): void;
  resolve(data: Output): void;
  reject(error: ManifestError): void;
}

interface Flight {
  requestId: number;
  transfer: Transfer;
  hashType: number;
  waiters: Set<Operation>;
  abort: AbortController;
}

function key(type: number, chunk: Chunk): string {
  return type + "/" + chunk.id;
}

function failIfAborted(signal: AbortSignal): void {
  if (signal.aborted) throw new ManifestError("cancelled", "read");
}

function integer(value: number, min: number): number {
  if (!Number.isSafeInteger(value) || value < min || value > 0x7fff_ffff) {
    throw new ManifestError("invalid_option", "open");
  }
  return value;
}

/** 每个固定清单有自己的传输队列、在途表与按展开字节计费的 LRU。 */
export class Reader {
  private readonly progress?: (event: Progress) => void;
  private readonly options: Required<Omit<ReaderOptions, "source" | "diagnosticLevel" | keyof Listeners>>;
  private readonly source?: BundleSource;
  private readonly cache = new Map<string, Uint8Array>();
  private readonly inflight = new Map<string, Flight>();
  private readonly interactive = new Set<Flight>();
  private readonly background = new Set<Flight>();
  private readonly operations = new Set<Operation>();
  private readonly counters: Stats = {
    logicalBytes: 0n, bundleRequests: 0, bundleBytes: 0n, expandedBytes: 0n,
    cacheHits: 0, cacheBytes: 0, sharedRequests: 0,
  };
  private active = 0;
  private nextRequest = 0;
  private closed = false;

  constructor(
    private readonly manifestId: bigint, private readonly core: Core, options: ReaderOptions,
    readonly diagnostic: ReturnType<typeof diagnostics>,
  ) {
    this.options = {
      zstd: options.zstd ?? "auto",
      cacheBytes: integer(options.cacheBytes ?? 16 * 1024 * 1024, 0),
      concurrency: integer(options.concurrency ?? 6, 1),
      attempts: integer(options.attempts ?? 1, 1),
      timeoutMs: integer(options.timeoutMs ?? 15000, 1),
    };
    this.source = options.source;
    this.progress = listener(options.onProgress);
  }

  get stats(): Stats {
    return { ...this.counters };
  }

  private store(id: string, bytes: Uint8Array): void {
    if (bytes.length > this.options.cacheBytes) return;
    while (this.counters.cacheBytes + bytes.length > this.options.cacheBytes) {
      const [oldest, value] = this.cache.entries().next().value!;
      this.cache.delete(oldest);
      this.counters.cacheBytes -= value.length;
    }
    this.cache.set(id, bytes);
    this.counters.cacheBytes += bytes.length;
  }

  read(
    owner: symbol, context: Context, plan: ReadPlan, ranges: readonly Span[],
    prefetch: boolean, signal?: AbortSignal,
  ): Promise<Output> {
    if (this.closed) throw new ManifestError("closed", "read", context);
    if (signal?.aborted) throw new ManifestError("cancelled", "read", context);
    if (!this.source && plan.parts.length) throw new ManifestError("source_required", "read", context);

    const total = ranges.reduce((sum, range) => sum + range.length, 0n);
    const limit = 256n * 1024n * 1024n;
    if (!prefetch && total > limit) {
      throw new ManifestError("limit_exceeded", "read", { ...context, expected: limit, actual: total });
    }
    const output = prefetch ? [] : ranges.map(({ length }) => new Uint8Array(Number(length)));
    this.counters.logicalBytes += total;
    return new Promise<Output>((resolve, reject) => {
      const cancel = () => this.finish(op, new ManifestError("cancelled", "read", context));
      const op: Operation = {
        owner, context, output, ranges, prefetch, resolve, reject,
        wanted: new Map(), pending: new Set(),
        unsubscribe: () => signal?.removeEventListener("abort", cancel),
        progress: {
          ...context, stage: "read", total, completed: 0n, transferred: 0n, expanded: 0n, reused: 0n,
        },
      };
      this.operations.add(op);
      signal?.addEventListener("abort", cancel, { once: true });

      // 同一个分片可能出现在多个逻辑位置。先保留所有写入目标，再按已验证缓存、
      // 共享请求和新增请求分类，避免对已命中的区间再次合并发包。
      for (const part of plan.parts) {
        const group = op.wanted.get(part.chunk.id);
        if (group) group.push(part);
        else op.wanted.set(part.chunk.id, [part]);
      }
      const missing: Chunk[] = [];
      const joined = new Set<Flight>();
      const hits: Chunk[] | undefined = this.diagnostic?.debug ? [] : undefined;
      let cachedAny = false;
      for (const parts of op.wanted.values()) {
        const chunk = parts[0]!.chunk;
        const id = key(plan.hashType, chunk);
        const cached = this.cache.get(id);
        const flight = this.inflight.get(id);
        if (cached) {
          this.cache.delete(id);
          this.cache.set(id, cached);
          this.counters.cacheHits++;
          this.deliver(op, chunk.id, cached, true);
          cachedAny = true;
          hits?.push(chunk);
        } else if (flight) {
          joined.add(flight);
          if (!prefetch && this.background.delete(flight)) this.interactive.add(flight);
        } else {
          missing.push(chunk);
        }
      }
      for (const flight of joined) {
        this.counters.sharedRequests++;
        op.pending.add(flight);
        flight.waiters.add(op);
      }
      const jobs = cachedAny || joined.size ? transfers(missing) : plan.transfers;
      for (const transfer of jobs) {
        const flight: Flight = {
          requestId: ++this.nextRequest, hashType: plan.hashType, transfer,
          waiters: new Set([op]), abort: new AbortController(),
        };
        op.pending.add(flight);
        for (const chunk of transfer.chunks) this.inflight.set(key(plan.hashType, chunk), flight);
        (prefetch ? this.background : this.interactive).add(flight);
      }
      if (this.diagnostic && hits) {
        for (const chunk of hits) {
          if (!this.operations.has(op)) return;
          this.diagnostic({
            ...context, component: "cache", stage: "read", level: "debug", event: "hit",
            chunkId: chunk.id, bundleId: chunk.bundleId, bytes: chunk.size,
          });
        }
        for (const job of joined) {
          if (!this.operations.has(op)) return;
          this.diagnostic({
            ...this.logical(op, job), ...this.physical(job), component: "cache", stage: "read", level: "debug", event: "join",
          });
        }
      }
      if (!op.pending.size) this.finish(op);
      else this.pump();
    });
  }

  private deliver(op: Operation, id: bigint, bytes: Uint8Array, reused: boolean): void {
    for (const part of op.wanted.get(id) ?? []) {
      if (!op.prefetch) {
        const slice = bytes.subarray(Number(part.offset), Number(part.offset + part.length));
        op.output[part.request]!.set(slice, Number(part.output));
      }
      op.progress.completed += part.length;
      if (reused) op.progress.reused += part.length;
    }
  }

  private physical(job: Flight): Context {
    const { bundleId, offset, length } = job.transfer;
    return {
      bundleId, bundleOffset: offset, bundleLength: length,
      requestId: job.requestId, hashType: job.hashType,
    };
  }

  /** 共享同一物理请求的各调用方可能只关心不同的逻辑片段。 */
  private logical(op: Operation, job: Flight, chunkId?: bigint): Context {
    const id = chunkId !== undefined && op.wanted.has(chunkId)
      ? chunkId : job.transfer.chunks.find((chunk) => op.wanted.has(chunk.id))?.id;
    if (id === undefined) return op.context;
    const part = op.wanted.get(id)![0]!;
    const range = op.ranges[part.request]!;
    return { ...op.context, rangeIndex: part.request, fileOffset: range.offset, fileLength: range.length };
  }

  private pump(): void {
    while (!this.closed && this.active < this.options.concurrency) {
      const queue = this.interactive.size ? this.interactive : this.background;
      const job = queue.values().next().value;
      if (!job) break;
      queue.delete(job);
      this.active++;
      void this.run(job).finally(() => {
        this.active--;
        this.pump();
      });
    }
  }

  private emit(job: Flight, fields: Diagnostic): void {
    if (!this.diagnostic || this.closed) return;
    for (const op of [...job.waiters]) {
      if (!this.operations.has(op)) continue;
      this.diagnostic({ ...this.logical(op, job, fields.chunkId), ...this.physical(job), ...fields });
    }
  }

  /** 即便自定义数据源忽略 AbortSignal，取消和超时也要及时释放调度名额。 */
  private async fetch(job: Flight, attempt: number): Promise<Uint8Array> {
    const { bundleId, offset, length } = job.transfer;
    const controller = new AbortController();
    const cancel = () => controller.abort(new ManifestError("cancelled", "fetch"));
    const timer = setTimeout(() => {
      controller.abort(new ManifestError("timeout", "fetch", {}, true));
    }, this.options.timeoutMs);
    const { signal } = controller;
    job.abort.signal.addEventListener("abort", cancel, { once: true });
    try {
      this.counters.bundleRequests++;
      const work = this.source!({
        manifestId: this.manifestId, bundleId, offset, length,
        requestId: job.requestId, attempt, signal,
      });
      const data = await cancellable(work, signal, "fetch");
      failIfAborted(job.abort.signal);
      const actual = BigInt(data.byteLength);
      this.counters.bundleBytes += actual;
      const owner = job.waiters.values().next().value;
      if (owner) owner.progress.transferred += actual;
      checkRead(actual, length);
      return data;
    } catch (cause) {
      // 只使用调度器内部的超时或取消原因，避免透传外部 AbortSignal 的任意文本。
      throw signal.aborted ? signal.reason : cause;
    } finally {
      clearTimeout(timer);
      job.abort.signal.removeEventListener("abort", cancel);
    }
  }

  private async attempt(job: Flight, attempt: number): Promise<Map<bigint, Uint8Array>> {
    const started = this.diagnostic?.debug ? performance.now() : 0;
    if (this.diagnostic?.debug) {
      this.emit(job, { component: "transport", stage: "fetch", event: "request", level: "debug", attempt });
    }
    failIfAborted(job.abort.signal);
    const raw = await this.fetch(job, attempt);
    if (this.diagnostic?.debug) this.emit(job, {
      component: "transport", stage: "fetch", event: "response", level: "debug",
      attempt, bytes: BigInt(raw.length), elapsedMs: performance.now() - started,
    });

    const verified = new Map<bigint, Uint8Array>();
    for (const chunk of job.transfer.chunks) {
      failIfAborted(job.abort.signal);
      const offset = chunk.offset - job.transfer.offset;
      const compressed = raw.subarray(Number(offset), Number(offset + chunk.compressedSize));
      const start = this.diagnostic?.debug ? performance.now() : 0;
      try {
        const bytes = new Uint8Array(Number(chunk.size));
        await decompressInto(compressed, bytes, this.options.zstd, job.abort.signal);
        failIfAborted(job.abort.signal);
        const actual = await hash(bytes, job.hashType);
        failIfAborted(job.abort.signal);
        this.core.verify(chunk.index, actual);
        verified.set(chunk.id, bytes);
        if (this.diagnostic?.debug) this.emit(job, {
          component: "codec", stage: "verify", event: "verified", level: "debug", chunkId: chunk.id,
          attempt, bytes: chunk.size, elapsedMs: performance.now() - start,
        });
      } catch (error) {
        throw failure(error, { chunkId: chunk.id, hashType: job.hashType }, "verification_failed", "verify");
      }
    }
    return verified;
  }

  private async run(job: Flight): Promise<void> {
    for (let attempt = 1; attempt <= this.options.attempts; ++attempt) {
      let verified: Map<bigint, Uint8Array>;
      try {
        verified = await this.attempt(job, attempt);
      } catch (cause) {
        if (job.abort.signal.aborted) return;
        const error = failure(cause, { ...this.physical(job), attempt }, "source_error", "fetch", true);
        if (!error.retryable || attempt === this.options.attempts) {
          this.forget(job);
          for (const op of job.waiters) {
            const context = this.logical(op, job, error.chunkId);
            this.finish(op, failure(error, context, error.code, error.stage));
          }
          return;
        }
        this.emit(job, {
          component: "transport", stage: error.stage, event: "retry", level: "warning",
          attempt, code: error.code, chunkId: error.chunkId,
        });
        continue;
      }
      if (job.abort.signal.aborted) return;
      this.forget(job);

      // 同一物理请求内的所有片均通过校验后才写入缓存，坏响应无法污染下一次读取。
      let expanded = 0n;
      for (const chunk of job.transfer.chunks) {
        this.store(key(job.hashType, chunk), verified.get(chunk.id)!);
        expanded += chunk.size;
      }
      this.counters.expandedBytes += expanded;
      let shared = false;
      for (const op of job.waiters) {
        op.pending.delete(job);
        if (!shared) op.progress.expanded += expanded;
        for (const [id, bytes] of verified) this.deliver(op, id, bytes, shared);
        shared = true;
        if (!op.pending.size) this.finish(op);
        else this.progress?.({ ...op.progress });
      }
      return;
    }
  }

  private forget(job: Flight): void {
    this.interactive.delete(job);
    this.background.delete(job);
    for (const chunk of job.transfer.chunks) {
      const id = key(job.hashType, chunk);
      // 监听者可能在收到失败时同步重试，旧作业收尾不能移除新请求。
      if (this.inflight.get(id) === job) this.inflight.delete(id);
    }
  }

  private finish(op: Operation, error?: ManifestError): void {
    if (!this.operations.delete(op)) return;
    op.unsubscribe();
    for (const job of op.pending) {
      job.waiters.delete(op);
      if (!job.waiters.size) {
        this.forget(job);
        job.abort.abort();
      }
    }
    const cancelled = error?.code === "cancelled" || error?.code === "closed";
    const stage = error ? (cancelled ? "cancelled" : "failed") : "complete";
    if (error) op.reject(error);
    else op.resolve(op.output);
    if (!this.closed) this.progress?.({ ...op.progress, stage });
    if (!this.closed) this.diagnostic?.({
      ...op.context, ...error, component: "reader", event: stage, stage: error?.stage ?? "read",
      level: error && !cancelled ? "error" : "info", bytes: op.progress.completed,
    });
  }

  close(owner?: symbol): void {
    if (!owner) {
      this.closed = true;
      this.cache.clear();
      this.counters.cacheBytes = 0;
    }
    for (const op of this.operations) {
      if (!owner || op.owner === owner) this.finish(op, new ManifestError("closed", "read", op.context));
    }
  }
}
