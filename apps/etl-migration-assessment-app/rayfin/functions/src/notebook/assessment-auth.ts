import { createHmac, timingSafeEqual } from "node:crypto";

import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import { isDeploymentOperator } from "../deployment/deployment-auth.js";

/** Notebook job handles stay valid long enough to poll a long assessment run. */
export const jobHandleTtlMs = 24 * 60 * 60_000;
export const defaultStartLimit = 10;
export const defaultStartWindowMs = 10 * 60_000;
const minHandleKeyBytes = 32;
const maxHandleLength = 1_024;
const handlePrefix = "ajh1";
const handlePattern = /^ajh1\.[A-Za-z0-9_-]{1,800}\.[A-Za-z0-9_-]{43}$/;
const jobIdPattern =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const maxTrackedCallers = 10_000;

interface SecretSource {
  getSecret(name: string): string | undefined;
}

interface JobHandlePayload {
  v: 1;
  job: string;
  sub: string;
  exp: number;
}

/** Assessment operators use the same exact-match, fail-closed allowlist as deployments. */
export function isAssessmentOperator(
  userId: string,
  configuredOperatorIds: string | undefined,
): boolean {
  return isDeploymentOperator(userId, configuredOperatorIds);
}

export function requireAssessmentOperator(
  userId: string,
  configuredOperatorIds: string | undefined,
): string {
  if (!isAssessmentOperator(userId, configuredOperatorIds)) {
    throw new UserThrownError(
      "Your Fabric App identity is not authorized to run assessments.",
    );
  }
  return userId;
}

/**
 * The HMAC key for job handles: ASSESSMENT_JOB_HANDLE_KEY, or a key derived from
 * DEPLOYMENT_CONFIRMATION_KEY with domain separation so neither token type can be
 * replayed as the other.
 */
export function jobHandleKey(ctx: SecretSource): string {
  const dedicated = ctx.getSecret("ASSESSMENT_JOB_HANDLE_KEY");
  if (dedicated) {
    if (Buffer.byteLength(dedicated, "utf8") < minHandleKeyBytes) {
      throw new UserThrownError(
        `The ASSESSMENT_JOB_HANDLE_KEY configuration must be at least ${minHandleKeyBytes} bytes.`,
      );
    }
    return dedicated;
  }
  const confirmationKey = ctx.getSecret("DEPLOYMENT_CONFIRMATION_KEY");
  if (!confirmationKey || Buffer.byteLength(confirmationKey, "utf8") < minHandleKeyBytes) {
    throw new UserThrownError(
      "The deployed app is missing the ASSESSMENT_JOB_HANDLE_KEY configuration.",
    );
  }
  return createHmac("sha256", confirmationKey)
    .update("assessment-job-handle/v1")
    .digest("base64url");
}

/** Bind a notebook job to the caller who started it, for a limited time. */
export function signJobHandle(
  jobInstanceId: string,
  callerId: string,
  key: string,
  now: number = Date.now(),
): string {
  if (!jobIdPattern.test(jobInstanceId) || !callerId) {
    throw new UserThrownError("The notebook job instance ID is invalid.");
  }
  const payload: JobHandlePayload = {
    v: 1,
    job: jobInstanceId,
    sub: callerId,
    exp: now + jobHandleTtlMs,
  };
  const encoded = Buffer.from(JSON.stringify(payload), "utf8").toString("base64url");
  return `${handlePrefix}.${encoded}.${handleSignature(encoded, key)}`;
}

/** Return the notebook job ID of a handle issued to ``callerId`` that has not expired. */
export function verifyJobHandle(
  handle: string,
  callerId: string,
  key: string,
  now: number = Date.now(),
): string {
  const invalid = new UserThrownError(
    "The assessment job handle is invalid, expired, or belongs to a different caller.",
  );
  if (typeof handle !== "string" || handle.length > maxHandleLength || !handlePattern.test(handle)) {
    throw invalid;
  }
  const [, encoded, signature] = handle.split(".");
  const expected = Buffer.from(handleSignature(encoded, key), "base64url");
  const received = Buffer.from(signature, "base64url");
  if (expected.length !== received.length || !timingSafeEqual(expected, received)) {
    throw invalid;
  }
  let payload: Partial<JobHandlePayload>;
  try {
    payload = JSON.parse(Buffer.from(encoded, "base64url").toString("utf8")) as Partial<JobHandlePayload>;
  } catch {
    throw invalid;
  }
  if (
    payload.v !== 1 ||
    typeof payload.job !== "string" ||
    !jobIdPattern.test(payload.job) ||
    payload.sub !== callerId ||
    typeof payload.exp !== "number" ||
    payload.exp <= now
  ) {
    throw invalid;
  }
  return payload.job;
}

function handleSignature(encodedPayload: string, key: string): string {
  return createHmac("sha256", key)
    .update(`${handlePrefix}.${encodedPayload}`)
    .digest("base64url");
}

/**
 * Sliding-window limit on assessment starts per caller.
 *
 * Best effort: counts live in this function instance's memory, so they reset on
 * restart and are not shared across scaled-out instances.
 */
export class StartRateLimiter {
  private readonly starts = new Map<string, number[]>();

  constructor(
    private readonly maxStarts: number = defaultStartLimit,
    private readonly windowMs: number = defaultStartWindowMs,
    private readonly clock: () => number = Date.now,
  ) {}

  consume(callerId: string): void {
    const now = this.clock();
    const recent = (this.starts.get(callerId) ?? []).filter(
      (startedAt) => startedAt > now - this.windowMs,
    );
    if (recent.length >= this.maxStarts) {
      this.starts.set(callerId, recent);
      const retryMinutes = Math.max(1, Math.ceil((recent[0] + this.windowMs - now) / 60_000));
      throw new UserThrownError(
        `Too many assessment runs were started. Try again in ${retryMinutes} minute(s).`,
      );
    }
    recent.push(now);
    this.starts.delete(callerId);
    this.starts.set(callerId, recent);
    if (this.starts.size > maxTrackedCallers) {
      const oldest = this.starts.keys().next().value;
      if (oldest !== undefined) this.starts.delete(oldest);
    }
  }
}
