import { UserThrownError } from "@microsoft/fabric-user-data-functions";

export function isDeploymentOperator(
  userId: string,
  configuredOperatorIds: string | undefined,
): boolean {
  if (!userId || !configuredOperatorIds) return false;
  return configuredOperatorIds
    .split(",")
    .map((value) => value.trim())
    .filter(Boolean)
    .includes(userId);
}

export function requireDeploymentOperator(
  userId: string,
  configuredOperatorIds: string | undefined,
): string {
  if (!isDeploymentOperator(userId, configuredOperatorIds)) {
    throw new UserThrownError(
      "Your Fabric App identity is not authorized to dispatch deployments.",
    );
  }
  return userId;
}

export function requireMatchingDeploymentOperator(
  manifestOperatorId: string,
  callerOperatorId: string,
): void {
  if (manifestOperatorId !== callerOperatorId) {
    throw new UserThrownError(
      "The deployment confirmation belongs to a different Fabric App identity.",
    );
  }
}
