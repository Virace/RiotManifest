/** 记录逻辑文件与压缩区间，禁止附带原始异常、URL、文件正文。 */
export interface Context {
  operationId?: string;
  requestId?: number;
  attempt?: number;
  manifestId?: bigint;
  fileId?: bigint;
  fileIndex?: number;
  rangeIndex?: number;
  fileOffset?: bigint;
  fileLength?: bigint;
  bundleId?: bigint;
  bundleOffset?: bigint;
  bundleLength?: bigint;
  chunkId?: bigint;
  hashType?: number;
}

export interface FailureContext extends Context {
  expected?: bigint;
  actual?: bigint;
  outOfBounds?: boolean;
  retryAfterMs?: number;
  retryStop?: "excluded" | "attempts" | "budget";
  wasmFrames?: readonly string[];
}

/** 可直接读取错误码、阶段和定位字段，不依赖诊断订阅。 */
export interface ManifestError extends FailureContext {}
export class ManifestError extends Error {
  constructor(
    readonly code: string,
    readonly stage: string,
    details: FailureContext = {},
    readonly retryable = false,
  ) {
    super(`RMAN ${stage} (${code})`);
    Object.assign(this, details);
  }

  override get name() {
    return "ManifestError";
  }
}

/** 只透传内部结构化错误，宿主异常文本可能含本机路径、响应体或凭证。 */
export function failure(
  cause: unknown, context: Context, code: string, stage: string, retryable = false,
): ManifestError {
  if (cause instanceof ManifestError) {
    return new ManifestError(cause.code, cause.stage, { ...context, ...cause }, cause.retryable);
  }
  if (cause instanceof WebAssembly.RuntimeError) {
    // 仅保留引擎能提供的函数编号和偏移，堆栈可能附带脚本 URL 及本机路径。
    const wasmFrames = cause.stack?.match(/wasm-function\[\d+\]:0x[0-9a-f]+/gi)?.slice(0, 16);
    return new ManifestError("wasm_trap", stage, { ...context, wasmFrames });
  }
  return new ManifestError(code, stage, context, retryable);
}

export interface Diagnostic extends FailureContext {
  level: "debug" | "info" | "warning" | "error";
  component: "core" | "transport" | "cache" | "reader" | "codec";
  stage: string;
  event: string;
  code?: string;
  elapsedMs?: number;
  delayMs?: number;
  remainingMs?: number;
  bytes?: bigint;
}

export interface Progress extends Context {
  stage: "read" | "complete" | "cancelled" | "failed";
  completed: bigint;
  total: bigint;
  transferred: bigint;
  expanded: bigint;
  reused: bigint;
}

export interface Listeners {
  onDiagnostic?: (event: Diagnostic) => void;
  onProgress?: (event: Progress) => void;
}

/** 在 Worker 内过滤级别。未订阅或只收摘要时，不构造逐片调试事件。 */
export function diagnostics(callback?: Listeners["onDiagnostic"], level: Diagnostic["level"] = "debug") {
  const send = listener(callback);
  if (!send) return undefined;
  const levels = ["debug", "info", "warning", "error"];
  const minimum = levels.indexOf(level);
  if (minimum < 0) throw new ManifestError("invalid_option", "open");
  return Object.assign((event: Diagnostic) => {
    if (levels.indexOf(event.level) >= minimum) send(event);
  }, { debug: minimum === 0 });
}

/** 监听者既可能同步抛错也可能返回拒绝的 Promise，二者均不能改变读取结果。 */
export function listener<T>(callback?: (event: T) => void): ((event: T) => void) | undefined {
  if (!callback) return undefined;
  return (event) => {
    try {
      const result: unknown = callback(event);
      if (result instanceof Promise) void result.catch(() => {});
    } catch {
      // 监听者不参与任务成败判断。
    }
  };
}

let sequence = 0;
export function validOperationId(value: string): boolean {
  return typeof value === "string" && /^[A-Za-z0-9_.-]{1,96}$/.test(value);
}

export function operationId(given?: string): string {
  if (given !== undefined && !validOperationId(given)) {
    throw new ManifestError("invalid_operation_id", "read");
  }
  return given ?? "rman-" + (++sequence);
}

export function integerOption(value: number, min: number, max = 0x7fff_ffff): number {
  if (!Number.isSafeInteger(value) || value < min || value > max) {
    throw new ManifestError("invalid_option", "open");
  }
  return value;
}

export function checkSize(actual: number, expected: number): void {
  if (actual !== expected) {
    throw new ManifestError("size_mismatch", "decompress", {
      expected: BigInt(expected), actual: BigInt(actual),
    }, true);
  }
}

/** 宿主回调未实现取消时，仍可及时结束等待并消费它迟到的结果或异常。 */
export async function cancellable<T>(
  work: T | Promise<T>, signal: AbortSignal | undefined, stage: string,
): Promise<T> {
  if (!signal) return work;
  let cancel: () => void;
  const aborted = new Promise<never>((_, reject) => {
    cancel = () => reject(new ManifestError("cancelled", stage));
    if (signal.aborted) cancel();
    else signal.addEventListener("abort", cancel, { once: true });
  });
  try {
    return await Promise.race([work, aborted]);
  } finally {
    signal.removeEventListener("abort", cancel!);
  }
}
