import {
  fetchBundles, localBundles, Manifest, ManifestError,
  type Diagnostic, type FailureContext, type FetchOptions, type FileInfo, type Listeners, type OpenOptions,
  type FileSpan, type Progress, type Query, type ReadBatch, type ReadBudget, type ReadOptions, type ReadPlan, type Span, type Summary,
} from "./index.js";
import { listener, validOperationId } from "./events.js";

export interface WorkerOptions extends Omit<OpenOptions, keyof Listeners | "source" | "zstd"> {
  source?: { urls: string | readonly string[]; rangeCheck?: FetchOptions["rangeCheck"] }
    | ReadonlyMap<bigint, Blob | Uint8Array>;
  zstd?: "auto" | "fallback";
}

type Command =
  | { action: "open"; raw: Uint8Array; options: WorkerOptions; progress: boolean; diagnostic: boolean }
  | { action: "files"; query: Query }
  | { action: "planBatches"; requests: readonly FileSpan[]; budget?: ReadBudget; operationId?: string }
  | { action: "plan" | "read" | "prefetch"; path: string; ranges: readonly Span[]; operationId?: string }
  | { action: "cancel" | "reset" };

interface Envelope {
  generation: number;
  id: number;
}

type Message = Command & Envelope;
type Reply = Envelope & {
  value?: unknown;
  error?: FailureContext & Pick<ManifestError, "code" | "stage" | "retryable">;
  diagnostic?: Diagnostic;
  progress?: Progress;
};

interface Pending {
  resolve(value: unknown): void;
  reject(error: ManifestError): void;
  unsubscribe(): void;
}

/** Worker 客户端。每次 open 先换代，拒绝旧版本请求并忽略已在传输中的旧回复。 */
export class ManifestWorker {
  private readonly port: Worker | MessagePort;
  private readonly pending = new Map<number, Pending>();
  private generation = 0;
  private next = 0;
  private closed = false;
  private readonly listeners: Listeners;

  constructor(listeners: Listeners = {}, port?: Worker | MessagePort) {
    this.listeners = {
      onDiagnostic: listener(listeners.onDiagnostic), onProgress: listener(listeners.onProgress),
    };
    this.port = port ?? new Worker(new URL("./worker-entry.js", import.meta.url), { type: "module" });
    this.port.addEventListener("message", this.receive);
    this.port.addEventListener("messageerror", this.crash);
    this.port.addEventListener("error", this.crash);
    if ("start" in this.port) this.port.start();
  }

  private receive = (event: Event): void => {
    const { generation, id, error, value, diagnostic, progress } = (event as MessageEvent<Reply>).data;
    if (generation !== this.generation || this.closed) return;
    const pending = this.pending.get(id);
    if (!pending) return;
    if (diagnostic) return this.listeners.onDiagnostic?.(diagnostic);
    if (progress) return this.listeners.onProgress?.(progress);
    this.pending.delete(id);
    pending.unsubscribe();
    if (error) pending.reject(new ManifestError(error.code, error.stage, error, error.retryable));
    else pending.resolve(value);
  };

  private crash = (): void => {
    this.shutdown("worker_failed");
  };

  private reset(code: string): void {
    ++this.generation;
    for (const pending of this.pending.values()) {
      pending.unsubscribe();
      pending.reject(new ManifestError(code, "read"));
    }
    this.pending.clear();
    this.port.postMessage({ action: "reset", generation: this.generation, id: 0 });
  }

  private call<T>(command: Command, signal?: AbortSignal): Promise<T> {
    if (this.closed) return Promise.reject(new ManifestError("closed", "read"));
    if (signal?.aborted) return Promise.reject(new ManifestError("cancelled", "read"));
    const id = ++this.next;
    const generation = this.generation;
    return new Promise((resolve, reject) => {
      const cancel = () => {
        this.pending.delete(id);
        reject(new ManifestError("cancelled", "read"));
        // 大清单的同步解析可能先于取消消息完成。换代可清掉已落地但调用方未接收的索引。
        if (command.action === "open") this.reset("cancelled");
        else this.port.postMessage({ action: "cancel", id, generation });
      };
      const unsubscribe = () => signal?.removeEventListener("abort", cancel);
      this.pending.set(id, { resolve: (value) => resolve(value as T), reject, unsubscribe });
      signal?.addEventListener("abort", cancel, { once: true });
      try {
        this.port.postMessage({ ...command, id, generation });
      } catch {
        this.pending.delete(id);
        unsubscribe();
        reject(new ManifestError("worker_message_failed", "read"));
      }
    });
  }

  open(raw: Uint8Array, { signal, ...options }: WorkerOptions = {}): Promise<Summary> {
    if (!this.closed) this.reset("version_mismatch");
    return this.call({
      action: "open", raw, options,
      progress: !!this.listeners.onProgress, diagnostic: !!this.listeners.onDiagnostic,
    }, signal);
  }

  files(query: Query = {}): Promise<FileInfo[]> {
    return this.call({ action: "files", query });
  }

  plan(path: string, ranges: readonly Span[], options?: Pick<ReadOptions, "operationId">): Promise<ReadPlan> {
    return this.call({ action: "plan", path, ranges, operationId: options?.operationId });
  }

  planBatches(requests: readonly FileSpan[], budget?: ReadBudget, options?: ReadOptions): Promise<ReadBatch[]> {
    return this.call({ action: "planBatches", requests, budget, operationId: options?.operationId }, options?.signal);
  }

  readMany(path: string, ranges: readonly Span[], options?: ReadOptions): Promise<Uint8Array<ArrayBuffer>[]> {
    return this.call({ action: "read", path, ranges, operationId: options?.operationId }, options?.signal);
  }

  async readAt(path: string, offset: bigint, length: bigint, options?: ReadOptions) {
    return (await this.readMany(path, [{ offset, length }], options))[0]!;
  }

  prefetch(path: string, ranges: readonly Span[], options?: ReadOptions): Promise<void> {
    return this.call({ action: "prefetch", path, ranges, operationId: options?.operationId }, options?.signal);
  }

  private shutdown(code: string): void {
    if (this.closed) return;
    this.closed = true;
    this.reset(code);
    this.port.removeEventListener("message", this.receive);
    this.port.removeEventListener("messageerror", this.crash);
    this.port.removeEventListener("error", this.crash);
    if ("terminate" in this.port) this.port.terminate();
    else this.port.close();
  }

  close(): void {
    this.shutdown("closed");
  }
}

/** 在专用 Worker 或 MessageChannel 对端运行。默认仅发送每次调用的终态消息。 */
export function serve(port: Pick<MessagePort, "postMessage" | "addEventListener">): void {
  let generation = 0;
  let manifest: Manifest | undefined;
  const active = new Map<string, {
    controller: AbortController;
    operationId: string;
    send(payload: Partial<Reply>): void;
  }>();

  // 即使应用复用同一个操作标识，也要按调用路由事件。客户端取消后会忽略在途的旧消息。
  function report(event: Diagnostic | Progress) {
    const task = active.get(event.operationId!);
    if (!task || task.controller.signal.aborted) return;
    event.operationId = task.operationId;
    task.send("level" in event ? { diagnostic: event } : { progress: event });
  }

  async function run(request: Message) {
    const { generation: revision, id } = request;
    if (request.action === "reset") {
      generation = revision;
      manifest?.close();
      manifest = undefined;
      for (const task of active.values()) task.controller.abort();
      active.clear();
      return;
    }
    if (revision !== generation) return;
    const route = "worker-" + id;
    if (request.action === "cancel") {
      active.get(route)?.controller.abort();
      return;
    }

    const controller = new AbortController();
    const signal = controller.signal;
    const operationId = (request.action === "open" ? request.options.operationId
      : "operationId" in request ? request.operationId : undefined) ?? route;
    const send = (payload: Partial<Reply>, transfer: Transferable[] = []) => {
      if (generation === revision && !signal.aborted) {
        port.postMessage({ ...payload, id, generation }, transfer);
      }
    };

    try {
      if (!validOperationId(operationId)) throw new ManifestError("invalid_operation_id", "read");
      active.set(route, { controller, operationId, send });
      if (request.action === "open") {
        const { source, ...options } = request.options;
        const next = await Manifest.open(request.raw, {
          ...options, signal, operationId: route,
          source: !source ? undefined : "urls" in source
            ? fetchBundles(source.urls, { rangeCheck: source.rangeCheck })
            : localBundles((id) => source.get(id)),
          onDiagnostic: request.diagnostic ? report : undefined,
          onProgress: request.progress ? report : undefined,
        });
        if (generation !== revision || signal.aborted) return next.close();
        manifest = next;
        return send({ value: next.summary });
      }
      if (!manifest) throw new ManifestError("closed", "read");
      if (request.action === "files") return send({ value: [...manifest.files(request.query)] });
      if (request.action === "planBatches") return send({ value: manifest.planBatches(request.requests, request.budget) });
      if (!("path" in request)) return;
      const file = manifest.openFile(request.path);
      const options = { signal, operationId: route };
      try {
        if (request.action === "plan") return send({ value: file.plan(request.ranges, options) });
        if (request.action === "prefetch") return send({ value: await file.prefetch(request.ranges, options) });
        const value = await file.readMany(request.ranges, options);
        send({ value }, value.map((bytes) => bytes.buffer));
      } finally {
        file.close();
      }
    } catch (error) {
      // Error 的结构化克隆不保留扩展字段，显式发送错误字段且排除原始堆栈。
      const fault = error instanceof ManifestError ? error : new ManifestError("worker_failed", "read");
      send({ error: { ...fault, ...(validOperationId(operationId) ? { operationId } : {}) } });
    } finally {
      active.delete(route);
    }
  }
  port.addEventListener("message", (event) => { void run(event.data); });
  if ("start" in port) (port as MessagePort).start();
}
