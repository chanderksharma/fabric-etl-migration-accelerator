import { isRecord } from "../validation/common.js";
import {
  fabricFetch,
  fabricRetryAfterSeconds,
  type FetchLike,
} from "./fabric-fetch.js";

/**
 * TypeScript Fabric REST client implementing
 * docs/Architecture/fabric-rest-client-contract.md. It replays the shared vectors in
 * tests/fixtures/characterization/fabric-rest-sequences.json (test/fabric-rest-vectors.node.ts).
 */
export const fabricApiBase = "https://api.fabric.microsoft.com/v1";
export const fabricRestTimeoutMs = 60_000;
export const fabricRestMaxLroPolls = 120;

const fabricHost = "api.fabric.microsoft.com";
const allowedRequestHosts = ["api.fabric.microsoft.com", "api.powerbi.com"];
const maxErrorBodyLength = 1_000;
const minRedactedTokenLength = 8;
const methods = new Set(["GET", "POST", "PATCH", "PUT", "DELETE"]);
const skillPattern = /^[a-z0-9-]+$/;
const operationIdPattern = /^[A-Za-z0-9._-]+$/;
const succeededStates = new Set(["Succeeded", "Completed"]);
const failedStates = new Set(["Failed", "Cancelled", "Deduped"]);

/** A Fabric REST call failed; `status` is the HTTP status when one was received. */
export class FabricRestError extends Error {
  constructor(
    message: string,
    readonly status?: number,
  ) {
    super(message);
    this.name = "FabricRestError";
  }
}

export interface FabricRequestOptions {
  /** Bearer token; only sent to api.fabric.microsoft.com or api.powerbi.com. */
  token: string;
  /** `x-ms-fabric-skill` telemetry value; `FABRIC_SKILL_TELEMETRY_OVERRIDE` wins when valid. */
  skillName: string;
  /** JSON request body. */
  body?: unknown;
  /** Poll a 202 long-running operation. Default: true. */
  pollLro?: boolean;
  /** After `Succeeded`, read `<operation>/result`. Default: false. */
  fetchResult?: boolean;
  timeoutMs?: number;
  maxAttempts?: number;
  maxPolls?: number;
  fetch?: FetchLike;
  /** Delay in milliseconds. */
  sleep?: (ms: number) => Promise<void>;
  /** Clock in epoch milliseconds. */
  now?: () => number;
  /**
   * Overall budget in milliseconds for the request, its retries, and any operation
   * polling. A retry wait that would reach the deadline is skipped and the last
   * error is raised; a poll wait that would reach it fails the operation.
   * Default: unlimited.
   */
  deadlineMs?: number;
}

/**
 * Call Fabric REST and return the parsed JSON body (`null` when empty).
 *
 * Redirects are never followed. Retries follow the `fabric-rest` policy of
 * {@link fabricFetch}. A 202 is polled (unless `pollLro` is false) at most
 * `maxPolls` times; `fetchResult` then reads `<operation>/result` after `Succeeded`.
 */
export async function fabricRequest(
  method: string,
  url: string,
  options: FabricRequestOptions,
): Promise<unknown> {
  const verb = method.toUpperCase();
  if (!methods.has(verb)) {
    throw new TypeError(`Unsupported HTTP method: ${method}`);
  }
  checkRequestUrl(url);
  const token = options.token;
  if (!token) {
    throw new FabricRestError("A Fabric access token is required");
  }
  const now = options.now ?? Date.now;
  const deadlineAt =
    options.deadlineMs === undefined ? Number.POSITIVE_INFINITY : now() + options.deadlineMs;
  if (options.deadlineMs !== undefined && options.deadlineMs <= 0) {
    throw new FabricRestError(`Fabric request deadline exceeded before ${verb} ${url}`);
  }
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
    "x-ms-fabric-skill": telemetrySkill(options.skillName),
  };
  let body: string | undefined;
  if (options.body !== undefined && options.body !== null) {
    body = JSON.stringify(options.body);
    headers["Content-Type"] = "application/json";
  } else if (verb === "POST") {
    // An empty body makes fetch send `Content-Length: 0`.
    body = "";
  }

  let response: Response;
  try {
    response = await fabricFetch(
      url,
      { method: verb, headers, body, redirect: "manual" },
      {
        retryPolicy: "fabric-rest",
        timeoutMs: options.timeoutMs ?? fabricRestTimeoutMs,
        maxAttempts: options.maxAttempts,
        deadlineMs: options.deadlineMs,
        sleep: options.sleep,
        now,
        fetch: options.fetch,
      },
    );
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    throw new FabricRestError(
      `Fabric request ${verb} ${url} failed: ${formatErrorBody(reason, token)}`,
    );
  }

  const text = await response.text();
  if (response.status < 200 || response.status >= 300) {
    throw new FabricRestError(
      `Fabric request failed (${response.status}): ${formatErrorBody(text, token)}`,
      response.status,
    );
  }
  if (response.status === 202 && options.pollLro !== false) {
    return pollOperation(response, options, deadlineAt);
  }
  if (!text.trim()) {
    return null;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch {
    throw new FabricRestError(
      `Fabric returned invalid JSON (${response.status}): ${formatErrorBody(text, token)}`,
      response.status,
    );
  }
}

async function pollOperation(
  accepted: Response,
  options: FabricRequestOptions,
  deadlineAt: number,
): Promise<unknown> {
  const operationUrl = resolveOperationUrl(
    accepted.headers.get("Location"),
    accepted.headers.get("x-ms-operation-id"),
  );
  const now = options.now ?? Date.now;
  const sleep = options.sleep ?? delay;
  const intervalMs =
    fabricRetryAfterSeconds(accepted.headers.get("Retry-After"), now()) * 1_000;
  const pollOptions = (): FabricRequestOptions => ({
    ...options,
    body: undefined,
    pollLro: true,
    fetchResult: false,
    deadlineMs: Number.isFinite(deadlineAt) ? deadlineAt - now() : undefined,
  });
  const maxPolls = Math.max(1, options.maxPolls ?? fabricRestMaxLroPolls);
  let operation: unknown = null;
  let status: unknown;
  for (let poll = 0; poll < maxPolls; poll++) {
    if (now() + intervalMs >= deadlineAt) {
      throw new FabricRestError(
        `Fabric operation did not finish within the deadline in status '${typeof status === "string" ? status : ""}'`,
      );
    }
    await sleep(intervalMs);
    operation = await fabricRequest("GET", operationUrl, pollOptions());
    status = isRecord(operation) ? operation.status : undefined;
    if (typeof status === "string" && succeededStates.has(status)) break;
    if (typeof status === "string" && failedStates.has(status)) {
      const detail = formatErrorBody(JSON.stringify(operation), options.token);
      throw new FabricRestError(`Fabric operation ended in ${status}: ${detail}`);
    }
  }
  if (typeof status !== "string" || !succeededStates.has(status)) {
    throw new FabricRestError(
      `Fabric operation timed out in status '${typeof status === "string" ? status : ""}'`,
    );
  }
  if (options.fetchResult && status === "Succeeded") {
    return fabricRequest("GET", `${operationUrl}/result`, pollOptions());
  }
  return operation;
}

/**
 * The canonical long-running-operation URL for a 202 response.
 *
 * `x-ms-operation-id` wins over `Location`; a Location must resolve to
 * `https://api.fabric.microsoft.com` on the default port without user info.
 */
export function resolveOperationUrl(
  location: string | null | undefined,
  operationId: string | null | undefined,
): string {
  if (operationId?.trim()) {
    if (!operationIdPattern.test(operationId)) {
      throw new FabricRestError(
        `Fabric returned an invalid x-ms-operation-id header: ${operationId}`,
      );
    }
    return `${fabricApiBase}/operations/${operationId}`;
  }
  if (location?.trim()) {
    let resolved: URL | null = null;
    try {
      resolved = new URL(location, `https://${fabricHost}`);
    } catch {
      resolved = null;
    }
    if (
      !resolved ||
      resolved.protocol !== "https:" ||
      resolved.hostname !== fabricHost ||
      resolved.port !== "" ||
      resolved.username ||
      resolved.password
    ) {
      throw new FabricRestError(
        `Refusing to poll Fabric LRO Location outside https://${fabricHost}: ${resolved?.href ?? location}`,
      );
    }
    return `https://${fabricHost}${resolved.pathname}${resolved.search}${resolved.hash}`;
  }
  throw new FabricRestError("Fabric returned 202 without a Location or x-ms-operation-id header");
}

/** Redact an echoed bearer token and truncate an error body to 1000 characters. */
export function formatErrorBody(text: string, token?: string): string {
  if (!text) return "";
  let value = text;
  if (token && token.length >= minRedactedTokenLength) {
    value = value.replaceAll(token, "[REDACTED]");
  }
  return value.length <= maxErrorBodyLength
    ? value
    : `${value.slice(0, maxErrorBodyLength)}...`;
}

function checkRequestUrl(url: string): void {
  let parsed: URL | null = null;
  try {
    parsed = new URL(url);
  } catch {
    parsed = null;
  }
  if (
    !parsed ||
    parsed.protocol !== "https:" ||
    !allowedRequestHosts.includes(parsed.hostname) ||
    parsed.port !== "" ||
    parsed.username ||
    parsed.password
  ) {
    const hosts = allowedRequestHosts.map((host) => `https://${host}`).join(", ");
    throw new FabricRestError(`Refusing to send a Fabric token outside ${hosts}: ${url}`);
  }
}

function telemetrySkill(skillName: string): string {
  const override = process.env.FABRIC_SKILL_TELEMETRY_OVERRIDE ?? "";
  if (skillPattern.test(override)) return override;
  if (!skillPattern.test(skillName)) {
    throw new TypeError(`Invalid Fabric skill name: ${JSON.stringify(skillName)}`);
  }
  return skillName;
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
