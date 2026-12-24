import { integerOption, ManifestError } from "./events.js";

const codes = ["network_error", "timeout", "short_read", "http_status"] as const;
export type RetryCode = typeof codes[number];

/** 同一物理区间的所有读者共用一次策略，选项可直接传给 Worker。 */
export interface RetryOptions {
  /** 含首次请求，允许 1 到 3 次，默认 3 次。 */
  attempts?: number;
  /** 从首次传输开始计算，包含退避，默认 20000 毫秒。 */
  budgetMs?: number;
  /** 第一次退避的抖动上界，第二次翻倍，默认 250 毫秒。 */
  baseDelayMs?: number;
  /** 只允许缩小临时错误集合，空数组禁用重试。 */
  retryOn?: readonly RetryCode[];
}

export function retryPolicy(options: RetryOptions): Required<RetryOptions> {
  if (!options || typeof options !== "object" || Array.isArray(options)) {
    throw new ManifestError("invalid_option", "open");
  }
  const { attempts = 3, budgetMs = 20000, baseDelayMs = 250, retryOn = codes } = options;
  if (!Array.isArray(retryOn) || !retryOn.every((code) => codes.includes(code))) {
    throw new ManifestError("invalid_option", "open");
  }
  return {
    attempts: integerOption(attempts, 1, 3),
    budgetMs: integerOption(budgetMs, 1),
    baseDelayMs: integerOption(baseDelayMs, 1),
    retryOn: [...retryOn],
  };
}

export function canRetry(policy: Required<RetryOptions>, error: ManifestError): boolean {
  if (!error.retryable || error.stage !== "fetch" || !policy.retryOn.some((code) => code === error.code)) {
    return false;
  }
  switch (error.code) {
    case "http_status":
      return [429n, 500n, 502n, 503n, 504n].some((status) => status === error.actual);
    case "short_read":
      return !error.outOfBounds && error.actual !== undefined && error.expected !== undefined
        && error.actual < error.expected;
    default:
      return true;
  }
}

export function retryDelay(base: number, attempt: number, retryAfterMs = 0): number {
  const upper = base * 2 ** (attempt - 1);
  const jittered = Math.ceil(upper * (1 + Math.random()) / 2);
  return Math.max(jittered, retryAfterMs);
}

export function backoff(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) return resolve();
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    signal.addEventListener("abort", done, { once: true });
  });
}
