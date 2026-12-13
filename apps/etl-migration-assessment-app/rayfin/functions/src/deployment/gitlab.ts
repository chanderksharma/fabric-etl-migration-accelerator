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

const defaultGitLabOrigin = "https://gitlab.com";

export function parseGitLabProject(projectUrl: string): { origin: string; project: string } {
  const url = new URL(projectUrl);
  const parts = url.pathname
    .replace(/\/$/, "")
    .replace(/\.git$/i, "")
    .split("/")
    .filter(Boolean);
  if (
    url.protocol !== "https:" ||
    url.username ||
    url.password ||
    url.search ||
    url.hash ||
    parts.length < 2 ||
    !parts.every((part) => part !== "-" && /^[A-Za-z0-9_.-]+$/.test(part))
  ) {
    throw new UserThrownError("Use an HTTPS GitLab project URL.");
  }
  return { origin: url.origin, project: parts.join("/") };
}

export async function validateGitLabTarget(
  ctx: SecretSource,
  projectUrl: string,
  requestedRef: string,
): Promise<string> {
  const { origin, project } = parseGitLabProject(projectUrl);
  const configuredOrigin = ctx.getSecret("GITLAB_BASE_URL") || defaultGitLabOrigin;
  if (new URL(configuredOrigin).origin.toLowerCase() !== origin.toLowerCase()) {
    throw new UserThrownError("The GitLab project origin does not match the configured server.");
  }
  const allowed = parseAllowedList(requiredSecret(ctx, "GITLAB_ALLOWED_PROJECTS"));
  if (!allowed.has(project.toLowerCase())) {
    throw new UserThrownError("The GitLab project is not in the server allow-list.");
  }
  const token = requiredSecret(ctx, "GITLAB_TOKEN");
  const metadata = await gitlabRequest(origin, project, "", token);
  const defaultBranch = metadata.default_branch;
  const projectId = metadata.id;
  if (typeof defaultBranch !== "string" || !defaultBranch || !projectId) {
    throw new UserThrownError("GitLab did not return the project deployment metadata.");
  }
  const ref = validateRef(requestedRef || defaultBranch);
  const encodedFile = encodeURIComponent(".gitlab-ci.yml");
  await gitlabRequest(origin, String(projectId), `/repository/files/${encodedFile}?ref=${encodeURIComponent(ref)}`, token);
  return ref;
}

export async function dispatchGitLab(
  ctx: SecretSource,
  manifest: DeploymentManifest,
  selection: DeploymentSelection,
  workspaceId: string,
): Promise<DeploymentDispatchItem> {
  const origin = ctx.getSecret("GITLAB_BASE_URL") || defaultGitLabOrigin;
  const token = requiredSecret(ctx, "GITLAB_TOKEN");
  const metadata = await gitlabRequest(origin, manifest.repository, "", token);
  const projectId = metadata.id;
  if (!projectId) {
    throw new Error("GitLab did not return the project ID.");
  }
  const deploymentId = randomUUID().replaceAll("-", "");
  const response = await gitlabRequest(
    origin,
    String(projectId),
    "/pipeline",
    token,
    {
      method: "POST",
      body: JSON.stringify({
        ref: manifest.ref,
        variables: [
          { key: "FABRIC_OPERATION", value: "Deploy" },
          { key: "DEPLOYMENT_ID", value: deploymentId },
          { key: "FABRIC_WORKSPACE_ID", value: workspaceId },
          { key: "ARTIFACT_ROOT", value: "generated-fabric-workflows" },
          { key: "TARGET", value: ciTarget(selection.target) },
          { key: "WORKFLOW_FILTER", value: selection.artifactPath },
          { key: "CONFLICT_BEHAVIOR", value: manifest.conflictBehavior },
          { key: "DRY_RUN", value: "false" },
        ],
      }),
    },
  );
  const pipelineId = response.id;
  const pipelineUrl = response.web_url;
  if ((!pipelineId && pipelineId !== 0) || typeof pipelineUrl !== "string") {
    throw new Error("GitLab did not return pipeline details.");
  }
  return {
    ...selection,
    status: "dispatched",
    deploymentId: String(pipelineId),
    runUrl: pipelineUrl,
  };
}

async function gitlabRequest(
  origin: string,
  project: string,
  path: string,
  token: string,
  init: RequestInit = {},
): Promise<Record<string, unknown>> {
  const response = await fetch(
    `${new URL(origin).origin}/api/v4/projects/${encodeURIComponent(project)}${path}`,
    {
      ...init,
      signal: AbortSignal.timeout(20_000),
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "PRIVATE-TOKEN": token,
        "User-Agent": "fabric-etl-migration-accelerator",
      },
    },
  );
  if (!response.ok) {
    throw await responseError("GitLab rejected the deployment request", response);
  }
  return (await response.json()) as Record<string, unknown>;
}
