import { randomUUID } from "node:crypto";

import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import { requiredSecret, type SecretSource } from "../context.js";
import { responseError } from "../http/errors.js";
import { ciTarget, parseAllowedList, validateRef } from "./selections.js";
import type {
  DeploymentDispatchItem,
  DeploymentManifest,
  DeploymentSelection,
} from "./types.js";

const deployWorkflow = "deploy-fabric-artifacts.yml";

export function parseGitHubRepository(repositoryUrl: string): string {
  const url = new URL(repositoryUrl);
  const parts = url.pathname.replace(/\.git$/i, "").split("/").filter(Boolean);
  if (
    url.protocol !== "https:" ||
    url.hostname !== "github.com" ||
    parts.length !== 2 ||
    !parts.every((part) => /^[A-Za-z0-9_.-]+$/.test(part))
  ) {
    throw new UserThrownError("Use an HTTPS GitHub repository URL.");
  }
  return parts.join("/");
}

export async function validateGitHubTarget(
  ctx: SecretSource,
  repository: string,
  requestedRef: string,
): Promise<string> {
  const allowed = parseAllowedList(requiredSecret(ctx, "GITHUB_ALLOWED_REPOSITORIES"));
  if (!allowed.has(repository.toLowerCase())) {
    throw new UserThrownError("The GitHub repository is not in the server allow-list.");
  }
  const token = requiredSecret(ctx, "GITHUB_TOKEN");
  const metadata = await githubRequest(repository, "", token);
  const defaultBranch = metadata.default_branch;
  if (typeof defaultBranch !== "string" || !defaultBranch) {
    throw new UserThrownError("GitHub did not return the repository default branch.");
  }
  const ref = validateRef(requestedRef || defaultBranch);
  await githubRequest(
    repository,
    `/actions/workflows/${encodeURIComponent(deployWorkflow)}`,
    token,
  );
  return ref;
}

export async function dispatchGitHub(
  ctx: SecretSource,
  manifest: DeploymentManifest,
  selection: DeploymentSelection,
  workspaceId: string,
): Promise<DeploymentDispatchItem> {
  const token = requiredSecret(ctx, "GITHUB_TOKEN");
  const deploymentId = randomUUID().replaceAll("-", "");
  await githubRequest(
    manifest.repository,
    `/actions/workflows/${encodeURIComponent(deployWorkflow)}/dispatches`,
    token,
    {
      method: "POST",
      body: JSON.stringify({
        ref: manifest.ref,
        inputs: {
          deployment_id: deploymentId,
          FABRIC_WORKSPACE_ID: workspaceId,
          artifact_root: "generated-fabric-workflows",
          target: ciTarget(selection.target),
          workflow_filter: selection.artifactPath,
          conflict_behavior: manifest.conflictBehavior,
          dry_run: false,
        },
      }),
    },
  );
  return {
    ...selection,
    status: "dispatched",
    deploymentId,
    runUrl: `https://github.com/${manifest.repository}/actions/workflows/${deployWorkflow}`,
  };
}

async function githubRequest(
  repository: string,
  path: string,
  token: string,
  init: RequestInit = {},
): Promise<Record<string, unknown>> {
  const response = await fetch(`https://api.github.com/repos/${repository}${path}`, {
    ...init,
    signal: AbortSignal.timeout(20_000),
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      "User-Agent": "fabric-etl-migration-accelerator",
      "X-GitHub-Api-Version": "2022-11-28",
    },
  });
  if (!response.ok) {
    throw await responseError("GitHub rejected the deployment request", response);
  }
  if (response.status === 204) return {};
  return (await response.json()) as Record<string, unknown>;
}
