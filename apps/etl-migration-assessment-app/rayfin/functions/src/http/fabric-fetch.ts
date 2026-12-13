export type FetchLike = (url: string, init: RequestInit) => Promise<Response>;

/**
 * - `transport` (default): OneLake DFS and Microsoft Graph traffic. Every method is retried
 *   on 429 and 503, at most 4 attempts, waiting for `Retry-After` (milliseconds precision)
 *   or 1, 2, 4 seconds of exponential backoff.
 * - `fabric-rest`: the shared Fabric REST contract
 *   (docs/Architecture/fabric-rest-client-contract.md). GET is retried on
 *   429/500/502/503/504 and other methods on 429/503, at most 6 attempts, waiting for
 *   the bounded `Retry-After` from {@link fabricRetryAfterSeconds}.
 */
export type FabricRetryPolicy = "transport" | "fabric-rest";

export interface FabricFetchOptions {
  /** Per-attempt timeout in milliseconds. Default: 30 seconds. */
  timeoutMs?: number;
  /** Total attempts, including the first request. Default: 4 (`transport`) or 6 (`fabric-rest`). */
  maxAttempts?: number;
  /** Upper bound for a single retry delay in milliseconds. Default: 60 seconds. */
  maxRetryDelayMs?: number;
  /** Retry policy. Default: `transport`. */
  retryPolicy?: FabricRetryPolicy;
  /**
   * Overall budget in milliseconds for all attempts and retry waits, measured with
   * `now`. Each attempt's timeout is clipped to the remaining budget, and when the
   * next retry wait would reach the deadline the last response is returned instead
   * of sleeping. Default: unlimited.
   */
  deadlineMs?: number;
  /** Injectable delay, used by tests. */
  sleep?: (ms: number) => Promise<void>;
  /** Injectable clock (epoch milliseconds) for `Retry-After` HTTP dates, used by tests. */
  now?: () => number;
  /** Injectable fetch, used by tests. Default: `globalThis.fetch` at call time. */
  fetch?: FetchLike;
}

export const defaultFabricFetchTimeoutMs = 30_000;
export const defaultFabricFetchMaxAttempts = 4;
export const defaultFabricFetchMaxRetryDelayMs = 60_000;
export const fabricRestMaxAttempts = 6;
export const fabricRestDefaultRetryAfterSeconds = 5;
export const fabricRestMaxRetryAfterSeconds = 60;

const transportRetryStatuses = new Set([429, 503]);
// GET is idempotent, so transient server errors are retried. Mutations are retried only on
// 429/503, which Fabric guarantees were not applied, to avoid duplicate creates.
const idempotentRetryStatuses = new Set([429, 500, 502, 503, 504]);
const mutationRetryStatuses = new Set([429, 503]);
const httpDatePattern =
  /^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), ([0-9]{2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) ([0-9]{4}) ([0-9]{2}):([0-9]{2}):([0-9]{2}) GMT$/;
const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/**
 * `fetch` for Fabric, OneLake, and Microsoft Graph calls.
 *
 * Every attempt is bounded by `AbortSignal.timeout`, and retryable responses
 * (see {@link FabricRetryPolicy}) are retried a bounded number of times. No sleep
 * follows the final attempt. Other responses and network errors are returned or
 * thrown unchanged.
 */
export async function fabricFetch(
  url: string,
  init: RequestInit = {},
  options: FabricFetchOptions = {},
): Promise<Response> {
  const policy = options.retryPolicy ?? "transport";
  const timeoutMs = options.timeoutMs ?? defaultFabricFetchTimeoutMs;
  const maxAttempts = Math.max(
    1,
    options.maxAttempts ??
      (policy === "fabric-rest" ? fabricRestMaxAttempts : defaultFabricFetchMaxAttempts),
  );
  const maxRetryDelayMs = options.maxRetryDelayMs ?? defaultFabricFetchMaxRetryDelayMs;
  const sleep = options.sleep ?? delay;
  const now = options.now ?? Date.now;
  const retryableStatuses =
    policy === "transport"
      ? transportRetryStatuses
      : (init.method ?? "GET").toUpperCase() === "GET"
        ? idempotentRetryStatuses
        : mutationRetryStatuses;
  const deadlineAt =
    options.deadlineMs === undefined ? Number.POSITIVE_INFINITY : now() + options.deadlineMs;

  for (let attempt = 1; ; attempt++) {
    const attemptTimeoutMs = Math.max(1, Math.min(timeoutMs, deadlineAt - now()));
    const timeoutSignal = AbortSignal.timeout(attemptTimeoutMs);
    const signal = init.signal
      ? AbortSignal.any([init.signal, timeoutSignal])
      : timeoutSignal;
    const attemptInit = { ...init, signal };
    const response = options.fetch
      ? await options.fetch(url, attemptInit)
      : await globalThis.fetch(url, attemptInit);
    if (!retryableStatuses.has(response.status) || attempt >= maxAttempts) {
      return response;
    }
    const retryAfter = response.headers.get("Retry-After");
    const retryDelay =
      policy === "fabric-rest"
        ? Math.min(fabricRetryAfterSeconds(retryAfter, now()) * 1_000, maxRetryDelayMs)
        : retryDelayMs(retryAfter, attempt, maxRetryDelayMs, now());
    if (now() + retryDelay >= deadlineAt) {
      return response;
    }
    await response.body?.cancel().catch(() => undefined);
    await sleep(retryDelay);
  }
}

/**
 * Resolve the delay before the next `transport` attempt from a `Retry-After`
 * header (delta-seconds or HTTP date), falling back to exponential backoff.
 */
export function retryDelayMs(
  retryAfter: string | null,
  attempt: number,
  maxRetryDelayMs: number = defaultFabricFetchMaxRetryDelayMs,
  now: number = Date.now(),
): number {
  let delayMs = 1_000 * 2 ** (attempt - 1);
  const value = retryAfter?.trim();
  if (value) {
    if (/^\d+$/.test(value)) {
      delayMs = Number(value) * 1_000;
    } else {
      const date = Date.parse(value);
      if (!Number.isNaN(date)) {
        delayMs = date - now;
      }
    }
  }
  return Math.min(Math.max(delayMs, 0), maxRetryDelayMs);
}

/**
 * The Fabric REST contract's bounded `Retry-After`, in whole seconds (1..60).
 *
 * Delta-seconds greater than zero are capped at 60. An IMF-fixdate HTTP-date
 * yields the whole seconds until that instant, rounded up and capped at 60.
 * Missing, zero, fractional, past, impossible, or other date forms yield 5.
 */
export function fabricRetryAfterSeconds(value: string | null | undefined, nowMs: number): number {
  const text = (value ?? "").trim();
  if (/^[0-9]+$/.test(text)) {
    const seconds = Number(text);
    return seconds > 0
      ? Math.min(seconds, fabricRestMaxRetryAfterSeconds)
      : fabricRestDefaultRetryAfterSeconds;
  }
  const match = httpDatePattern.exec(text);
  if (match) {
    const [day, year, hour, minute, second] = [1, 3, 4, 5, 6].map((index) =>
      Number(match[index]),
    );
    const month = months.indexOf(match[2]);
    const target = new Date(0);
    target.setUTCFullYear(year, month, day);
    target.setUTCHours(hour, minute, second, 0);
    const valid =
      year >= 1 &&
      target.getUTCFullYear() === year &&
      target.getUTCMonth() === month &&
      target.getUTCDate() === day &&
      target.getUTCHours() === hour &&
      target.getUTCMinutes() === minute &&
      target.getUTCSeconds() === second;
    if (valid) {
      const seconds = Math.ceil((target.getTime() - nowMs) / 1_000);
      if (seconds > 0) {
        return Math.min(seconds, fabricRestMaxRetryAfterSeconds);
      }
    }
  }
  return fabricRestDefaultRetryAfterSeconds;
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
