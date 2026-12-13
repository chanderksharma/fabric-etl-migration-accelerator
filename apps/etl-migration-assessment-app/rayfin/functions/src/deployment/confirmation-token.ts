import { createHmac, timingSafeEqual } from "node:crypto";

import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import { requiredSecret, type SecretSource } from "../context.js";
import { isConfirmationTokenId } from "./confirmation-replay.js";
import type { DeploymentManifest } from "./types.js";

const minConfirmationKeyBytes = 32;

export function deploymentConfirmationKey(ctx: SecretSource): string {
  return requireStrongConfirmationKey(requiredSecret(ctx, "DEPLOYMENT_CONFIRMATION_KEY"));
}

export function requireStrongConfirmationKey(value: string): string {
  if (Buffer.byteLength(value, "utf8") < minConfirmationKeyBytes) {
    throw new UserThrownError(
      `The DEPLOYMENT_CONFIRMATION_KEY configuration must be at least ${minConfirmationKeyBytes} bytes.`,
    );
  }
  return value;
}

export function signManifest(manifest: DeploymentManifest, key: string): string {
  const payload = Buffer.from(JSON.stringify(manifest), "utf8").toString("base64url");
  const signature = createHmac("sha256", key).update(payload).digest("base64url");
  return `${payload}.${signature}`;
}

export function publicDeploymentManifest(
  manifest: DeploymentManifest,
): Omit<DeploymentManifest, "operatorId" | "jti"> {
  return {
    version: manifest.version,
    provider: manifest.provider,
    repository: manifest.repository,
    ref: manifest.ref,
    conflictBehavior: manifest.conflictBehavior,
    selections: manifest.selections,
    expiresAt: manifest.expiresAt,
  };
}

export function verifyManifest(token: string, key: string): DeploymentManifest {
  const [payload, signature, extra] = token.split(".");
  if (!payload || !signature || extra) {
    throw new UserThrownError("The deployment confirmation token is malformed.");
  }
  const expected = createHmac("sha256", key).update(payload).digest();
  const received = Buffer.from(signature, "base64url");
  if (expected.length !== received.length || !timingSafeEqual(expected, received)) {
    throw new UserThrownError("The deployment confirmation token is invalid.");
  }
  const parsed = JSON.parse(Buffer.from(payload, "base64url").toString("utf8")) as DeploymentManifest;
  if (
    parsed.version !== 3 ||
    !isConfirmationTokenId(parsed.jti) ||
    typeof parsed.operatorId !== "string" ||
    !parsed.operatorId ||
    (parsed.provider !== "github" && parsed.provider !== "gitlab") ||
    !Array.isArray(parsed.selections)
  ) {
    throw new UserThrownError("The deployment confirmation manifest is invalid.");
  }
  return parsed;
}
