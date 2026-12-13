import { randomUUID } from "node:crypto";

import { UserThrownError } from "@microsoft/fabric-user-data-functions";

/**
 * Log upstream failure detail server-side and return a reference the client
 * can quote without exposing the upstream response.
 */
export function logServerError(summary: string, detail: unknown): string {
  const correlationId = randomUUID();
  const text = detail instanceof Error ? (detail.stack ?? detail.message) : detail;
  console.error(
    `[${correlationId}] ${summary}:`,
    typeof text === "string" ? redactSecrets(text) : text,
  );
  return correlationId;
}

function redactSecrets(value: string): string {
  return value.replace(/\bBearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer [redacted]");
}

export function clientSafeErrorMessage(reason: unknown, fallback: string): string {
  if (reason instanceof UserThrownError) {
    return reason.message;
  }
  const correlationId = logServerError(fallback, reason);
  return `${fallback}. Reference: ${correlationId}`;
}

export async function responseError(prefix: string, response: Response): Promise<Error> {
  const detail = (await response.text().catch(() => "")).slice(0, 2_000);
  const correlationId = logServerError(
    `${prefix} (${response.status})`,
    detail || response.statusText,
  );
  return new UserThrownError(
    `${prefix} (HTTP ${response.status}). Reference: ${correlationId}`,
  );
}
