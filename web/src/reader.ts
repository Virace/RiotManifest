import { decompressInto, hash, type Zstd } from "./codec.js";
import type { Chunk, Core, Part, ReadPlan, Span, Transfer } from "./core.js";
import {
  cancellable, failure, integerOption, listener, ManifestError, type Context, type Diagnostic, type diagnostics, type Listeners,
  type Progress,
} from "./events.js";
import { backoff, canRetry, retryDelay, retryPolicy, type RetryOptions } from "./retry.js";
import { checkRead, type BundleSource } from "./source.js";

export interface ReaderOptions extends Listeners {
  diagnosticLevel?: Diagnostic["level"];
  source?: BundleSource;
  zstd?: Zstd;
  cacheBytes?: number;
  /** 每次按需请求的累计间隙字节上限，0 仅合并紧邻分片，最大 32768。 */
  readGapBytes?: number;
  concurrency?: number;
  /** 旧模式按 retryable 立即重试，默认只取一次。与 retry 互斥。 */
  attempts?: number;
  retry?: RetryOptions;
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
  /** 校验成功的目标分片压缩字节数，不计间隙、缓存及在途复用。 */
  usefulBytes: bigint;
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
  replan?: boolean;
  resume?: { attempt: number; deadline: number };
}

function key(type: number, chunk: Chunk): string {
  return type + "/" + chunk.id;
}

function failIfAborted(signal: AbortSignal): void {
  if (signal.aborted) throw new ManifestError("cancelled", "read");
}

/** 每个固定清单有自己的传输队列、在途表与按展开字节计费的 LRU。 */
export class Reader {
  private readonly progress?: (event: Progress) => void;
  private readonly options: Required<Pick<ReaderOptions, "zstd" | "cacheBytes" | "concurrency" | "attempts" | "timeoutMs">>;
  private readonly retry?: Required<RetryOptions>;
  private readonly source?: BundleSource;
  private readonly cache = new Map<string, Uint8Array>();
  private readonly inflight = new Map<string, Flight>();
  private readonly interactive = new Set<Flight>();
  private readonly background = new Set<Flight>();
  private readonly operations = new Set<Operation>();
  private readonly counters: Stats = {
    logicalBytes: 0n, bundleRequests: 0, bundleBytes: 0n, usefulBytes: 0n, expandedBytes: 0n,
    cacheHits: 0, cacheBytes: 0, sharedRequests: 0,
  };
  private active = 0;
  private nextRequest = 0;
  private closed = false;

  constructor(
    private readonly manifestId: bigint, private readonly core: Core, options: ReaderOptions,
    readonly diagnostic: ReturnType<typeof diagnostics>,
  ) {
    if (options.retry !== undefined) {
      if (options.attempts !== undefined) throw new ManifestError("invalid_option", "open");
      this.retry = retryPolicy(options.retry);
    }
    this.options = {
      zstd: options.zstd ?? "auto",
      cacheBytes: integerOption(options.cacheBytes ?? 16 * 1024 * 1024, 0),
      concurrency: integerOption(options.concurrency ?? 6, 1),
      attempts: this.retry?.attempts ?? integerOption(options.attempts ?? 1, 1),
      timeoutMs: integerOption(options.timeoutMs ?? 15000, 1),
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
    owner: symbol, context: Context, plan: Pick<ReadPlan, "hashType" | "parts">, ranges: readonly Span[],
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
          hits?.push(chunk);
        } else if (flight) {
          joined.add(flight);
          if (!prefetch && this.background.delete(flight)) this.interactive.add(flight);
        } else {
          missing.push(chunk);
        }
      }
      let jobs: Transfer[];
      try {
        jobs = this.core.transfers(missing);
      } catch (cause) {
        this.finish(op, failure(cause, context, "plan_failed", "plan"));
        return;
      }
      for (const flight of joined) {
        this.counters.sharedRequests++;
        op.pending.add(flight);
        flight.waiters.add(op);
      }
      for (const transfer of jobs) {
        this.enqueue({
          requestId: ++this.nextRequest, hashType: plan.hashType, transfer,
          waiters: new Set([op]), abort: new AbortController(),
        });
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

  private enqueue(job: Flight): void {
    let background = true;
    for (const op of job.waiters) {
      op.pending.add(job);
      if (!op.prefetch) background = false;
    }
    for (const chunk of job.transfer.chunks) this.inflight.set(key(job.hashType, chunk), job);
    (background ? this.background : this.interactive).add(job);
  }

  /** 取消可能在中间留下超预算的空隙。分拆后的请求共用原截止时间和剩余次数。 */
  private replan(job: Flight, attempt: number, deadline: number): boolean {
    const transfers = this.core.transfers([...job.transfer.chunks]);
    if (transfers.length === 1) {
      job.transfer = transfers[0]!;
      job.replan = false;
      return false;
    }
    this.forget(job);
    for (const op of job.waiters) op.pending.delete(job);
    for (const [i, transfer] of transfers.entries()) {
      const waiters = new Set([...job.waiters].filter(op => transfer.chunks.some(c => op.wanted.has(c.id))));
      this.enqueue({
        requestId: i === 0 ? job.requestId : ++this.nextRequest, hashType: job.hashType,
        transfer, waiters, abort: new AbortController(), resume: { attempt, deadline },
      });
    }
    return true;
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
  private async fetch(job: Flight, attempt: number, deadline: number): Promise<Uint8Array> {
    const { bundleId, offset, length } = job.transfer;
    const start = performance.now();
    const expires = Math.min(start + this.options.timeoutMs, deadline);
    const timeout = () => new ManifestError("timeout", "fetch",
      expires === deadline ? { retryStop: "budget" } : {}, true);
    if (expires <= start) throw timeout();
    const controller = new AbortController();
    const cancel = () => controller.abort(new ManifestError("cancelled", "fetch"));
    const timer = setTimeout(() => controller.abort(timeout()), Math.ceil(expires - start));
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
      // 后台标签页的定时器可能迟到，不能接受已过总时限的响应。
      if (this.retry && performance.now() >= expires) throw timeout();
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

  private async attempt(job: Flight, attempt: number, deadline: number): Promise<Map<bigint, Uint8Array>> {
    const started = this.diagnostic?.debug ? performance.now() : 0;
    failIfAborted(job.abort.signal);
    const raw = await this.fetch(job, attempt, deadline);
    if (this.diagnostic?.debug) this.emit(job, {
      component: "transport", stage: "fetch", event: "response", level: "debug",
      attempt, bytes: BigInt(raw.length), elapsedMs: performance.now() - started,
    });

    const verified = new Map<bigint, Uint8Array>();
    for (const chunk of job.transfer.chunks) {
      failIfAborted(job.abort.signal);
      if (job.replan && this.inflight.get(key(job.hashType, chunk)) !== job) continue;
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
        if (job.replan && this.inflight.get(key(job.hashType, chunk)) !== job) continue;
        throw failure(error, { chunkId: chunk.id, hashType: job.hashType }, "verification_failed", "verify");
      }
    }
    return verified;
  }

  /** 同一请求的后来者沿用原有截止时间，退避结束时再检查取消与余额。 */
  private async retryOrStop(
    job: Flight, attempt: number, deadline: number, error: ManifestError,
  ): Promise<ManifestError | undefined> {
    const event = {
      component: "transport", stage: error.stage, event: "retry", level: "warning",
      attempt, code: error.code, chunkId: error.chunkId,
    } as const;
    if (!this.retry) {
      if (!error.retryable || attempt === this.options.attempts) return error;
      this.emit(job, event);
      return;
    }
    if (!canRetry(this.retry, error)) {
      const { retryable, ...details } = error;
      return new ManifestError(error.code, error.stage, { ...details, retryStop: "excluded" });
    }
    const remainingMs = Math.floor(deadline - performance.now());
    if (error.retryStop === "budget" || attempt === this.options.attempts || remainingMs <= 0) {
      error.retryStop ??= remainingMs <= 0 ? "budget" : "attempts";
      return error;
    }
    const delayMs = retryDelay(this.retry.baseDelayMs, attempt, error.retryAfterMs);
    if (delayMs >= remainingMs) {
      error.retryStop = "budget";
      return error;
    }
    this.emit(job, {
      ...event, delayMs, remainingMs, retryAfterMs: error.retryAfterMs,
      expected: error.expected, actual: error.actual,
    });
    if (delayMs < deadline - performance.now()) {
      await backoff(delayMs, job.abort.signal);
      if (performance.now() < deadline) return;
    }
    error.retryStop = "budget";
    return error;
  }

  private async run(job: Flight): Promise<void> {
    const deadline = job.resume?.deadline ?? (this.retry ? performance.now() + this.retry.budgetMs : Infinity);
    for (let attempt = job.resume?.attempt ?? 1; attempt <= this.options.attempts; ++attempt) {
      let verified: Map<bigint, Uint8Array>;
      try {
        if (job.replan && this.replan(job, attempt, deadline)) return;
        if (this.diagnostic?.debug) {
          this.emit(job, { component: "transport", stage: "fetch", event: "request", level: "debug", attempt });
          // 监听者可能同步取消部分读者，发包前再次核对范围。
          if (job.abort.signal.aborted) return;
          if (job.replan && this.replan(job, attempt, deadline)) return;
        }
        verified = await this.attempt(job, attempt, deadline);
      } catch (cause) {
        if (job.abort.signal.aborted) return;
        const fault = failure(cause, { ...this.physical(job), attempt }, "source_error", "fetch", true);
        const error = await this.retryOrStop(job, attempt, deadline, fault);
        if (job.abort.signal.aborted) return;
        if (!error) continue;
        this.forget(job);
        for (const op of job.waiters) {
          const context = this.logical(op, job, error.chunkId);
          this.finish(op, failure(error, context, error.code, error.stage));
        }
        return;
      }
      if (job.abort.signal.aborted) return;
      this.forget(job);

      // 同一物理请求内的所有片均通过校验后才写入缓存，坏响应无法污染下一次读取。
      let expanded = 0n;
      for (const chunk of job.transfer.chunks) {
        this.store(key(job.hashType, chunk), verified.get(chunk.id)!);
        this.counters.usefulBytes += chunk.compressedSize;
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
      } else if (job.transfer.chunks.length > 1) {
        // 已发出的响应仍以原始 offset 切片，下次发包前再缩小物理范围。
        const waiters = [...job.waiters];
        const chunks = job.transfer.chunks.filter(chunk => {
          if (waiters.some(other => other.wanted.has(chunk.id))) return true;
          const id = key(job.hashType, chunk);
          if (this.inflight.get(id) === job) this.inflight.delete(id);
          return false;
        });
        if (chunks.length < job.transfer.chunks.length) {
          job.transfer = { ...job.transfer, chunks };
          job.replan = true;
        }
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
