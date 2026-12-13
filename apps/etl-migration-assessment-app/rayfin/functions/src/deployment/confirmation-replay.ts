import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import { fabricFetch } from "../http/fabric-fetch.js";

export const consumedConfirmationsFolder = "Files/app-state/deployment-confirmations";
const jtiPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const maxRememberedTokens = 10_000;

type Fetch = (url: string, init?: RequestInit) => Promise<Response>;

/** Records deployment confirmation token IDs so each token dispatches at most once. */
export interface ConsumedTokenStore {
  /** Return true on the first claim of ``jti``, false when it was already used. */
  claim(jti: string, expiresAt: number): Promise<boolean>;
}

export function isConfirmationTokenId(value: unknown): value is string {
  return typeof value === "string" && jtiPattern.test(value);
}

/**
 * Per-instance memory of used tokens until they expire. It rejects a replay to the same
 * instance without a storage round trip; the OneLake store makes the claim durable and
 * shared across instances.
 */
export class MemoryConsumedTokenStore implements ConsumedTokenStore {
  private readonly used = new Map<string, number>();

  constructor(private readonly clock: () => number = Date.now) {}

  async claim(jti: string, expiresAt: number): Promise<boolean> {
    const now = this.clock();
    for (const [key, expiry] of this.used) {
      if (expiry <= now) this.used.delete(key);
    }
    if (this.used.has(jti)) return false;
    if (this.used.size >= maxRememberedTokens) {
      const oldest = this.used.keys().next().value;
      if (oldest !== undefined) this.used.delete(oldest);
    }
    this.used.set(jti, expiresAt);
    return true;
  }
}

/**
 * Durable single-use claims: one empty OneLake file per token ID, created with
 * ``If-None-Match: *`` so only the first concurrent claim can succeed.
 */
export class OneLakeConsumedTokenStore implements ConsumedTokenStore {
  constructor(
    private readonly baseUrl: string,
    private readonly headers: Record<string, string>,
    private readonly fetchImpl: Fetch = fabricFetch,
  ) {}

  async claim(jti: string): Promise<boolean> {
    if (!isConfirmationTokenId(jti)) {
      throw new UserThrownError("The deployment confirmation token is invalid.");
    }
    let path = "";
    for (const segment of consumedConfirmationsFolder.split("/")) {
      path = path ? `${path}/${segment}` : segment;
      if (path === "Files") continue;
      const directory = await this.fetchImpl(`${this.baseUrl}/${path}?resource=directory`, {
        method: "PUT",
        headers: this.headers,
      });
      if (!directory.ok && directory.status !== 409) {
        throw new UserThrownError(
          `OneLake could not record the deployment confirmation (HTTP ${directory.status}).`,
        );
      }
    }
    const response = await this.fetchImpl(
      `${this.baseUrl}/${consumedConfirmationsFolder}/${jti.toLowerCase()}?resource=file`,
      { method: "PUT", headers: { ...this.headers, "If-None-Match": "*" } },
    );
    if (response.ok) return true;
    if (response.status === 409 || response.status === 412) return false;
    throw new UserThrownError(
      `OneLake could not record the deployment confirmation (HTTP ${response.status}).`,
    );
  }
}

/** Claim in memory first, then durably; either refusal means the token was already used. */
export async function claimConfirmationToken(
  jti: string,
  expiresAt: number,
  stores: readonly ConsumedTokenStore[],
): Promise<void> {
  if (!isConfirmationTokenId(jti)) {
    throw new UserThrownError("The deployment confirmation token is invalid.");
  }
  for (const store of stores) {
    if (!(await store.claim(jti, expiresAt))) {
      throw new UserThrownError(
        "This deployment confirmation was already used. Preview the manifest again.",
      );
    }
  }
}
