import { randomUUID } from "node:crypto";

import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import { type FabricCallContext, requiredSecret } from "../context.js";
import { clientSafeErrorMessage } from "../http/errors.js";
import { oneLakeBaseUrl, oneLakeHeaders } from "../intake/onelake.js";
import { isAssessmentOperator } from "../notebook/assessment-auth.js";
import {
  claimConfirmationToken,
  MemoryConsumedTokenStore,
  OneLakeConsumedTokenStore,
} from "./confirmation-replay.js";
import {
  deploymentConfirmationKey,
  publicDeploymentManifest,
  signManifest,
  verifyManifest,
} from "./confirmation-token.js";
import {
  isDeploymentOperator,
  requireDeploymentOperator,
  requireMatchingDeploymentOperator,
} from "./deployment-auth.js";
import { dispatchGitHub, parseGitHubRepository, validateGitHubTarget } from "./github.js";
import { dispatchGitLab, parseGitLabProject, validateGitLabTarget } from "./gitlab.js";
import {
  parseConflictBehavior,
  parseDeploymentSelections,
  parseProvider,
} from "./selections.js";
import type {
  DeploymentConfiguration,
  DeploymentDispatchItem,
  DeploymentDispatchResult,
  DeploymentManifest,
  DeploymentPreview,
} from "./types.js";

const consumedConfirmations = new MemoryConsumedTokenStore();
const previewLifetimeMs = 10 * 60_000;

export function getDeploymentConfiguration(ctx: FabricCallContext): DeploymentConfiguration {
  const callerId = ctx.user.id;
  return {
    githubConfigured: Boolean(
      ctx.getSecret("GITHUB_TOKEN") &&
        ctx.getSecret("GITHUB_ALLOWED_REPOSITORIES"),
    ),
    gitlabConfigured: Boolean(
      ctx.getSecret("GITLAB_TOKEN") &&
        ctx.getSecret("GITLAB_ALLOWED_PROJECTS"),
    ),
    deploymentAuthorized: isDeploymentOperator(
      callerId,
      ctx.getSecret("DEPLOYMENT_OPERATOR_IDS"),
    ),
    assessmentAuthorized: isAssessmentOperator(
      callerId,
      ctx.getSecret("ASSESSMENT_OPERATOR_IDS"),
    ),
    callerId,
  };
}

/** Validate a deployment request and return its manifest with a signed, single-use confirmation. */
export async function previewDeployment(
  providerValue: string,
  repositoryUrl: string,
  refValue: string,
  conflictBehaviorValue: string,
  selectionsJson: string,
  ctx: FabricCallContext,
): Promise<DeploymentPreview> {
  const operatorId = requireDeploymentOperator(
    ctx.user.id,
    ctx.getSecret("DEPLOYMENT_OPERATOR_IDS"),
  );
  const provider = parseProvider(providerValue);
  const conflictBehavior = parseConflictBehavior(conflictBehaviorValue);
  const selections = parseDeploymentSelections(selectionsJson);
  const repository =
    provider === "github"
      ? parseGitHubRepository(repositoryUrl)
      : parseGitLabProject(repositoryUrl).project;
  const ref =
    provider === "github"
      ? await validateGitHubTarget(ctx, repository, refValue)
      : await validateGitLabTarget(ctx, repositoryUrl, refValue);
  const manifest: DeploymentManifest = {
    version: 3,
    jti: randomUUID(),
    operatorId,
    provider,
    repository,
    ref,
    conflictBehavior,
    selections,
    expiresAt: new Date(Date.now() + previewLifetimeMs).toISOString(),
  };

  return {
    manifest: publicDeploymentManifest(manifest),
    confirmationToken: signManifest(manifest, deploymentConfirmationKey(ctx)),
  };
}

/** Dispatch a previewed manifest once; each selection reports its own success or failure. */
export async function dispatchDeployment(
  confirmationToken: string,
  ctx: FabricCallContext,
): Promise<DeploymentDispatchResult> {
  const operatorId = requireDeploymentOperator(
    ctx.user.id,
    ctx.getSecret("DEPLOYMENT_OPERATOR_IDS"),
  );
  const manifest = verifyManifest(confirmationToken, deploymentConfirmationKey(ctx));
  requireMatchingDeploymentOperator(manifest.operatorId, operatorId);
  const expiresAt = Date.parse(manifest.expiresAt);
  if (!(expiresAt > Date.now())) {
    throw new UserThrownError("The deployment preview expired. Preview the manifest again.");
  }

  const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
  await claimConfirmationToken(manifest.jti, expiresAt, [
    consumedConfirmations,
    new OneLakeConsumedTokenStore(oneLakeBaseUrl(ctx), oneLakeHeaders(ctx.Tokens.Storage)),
  ]);
  const results: DeploymentDispatchItem[] = [];
  for (const selection of manifest.selections) {
    try {
      results.push(
        manifest.provider === "github"
          ? await dispatchGitHub(ctx, manifest, selection, workspaceId)
          : await dispatchGitLab(ctx, manifest, selection, workspaceId),
      );
    } catch (reason) {
      results.push({
        ...selection,
        status: "failed",
        error: clientSafeErrorMessage(reason, "The deployment dispatch failed"),
      });
    }
  }

  return {
    provider: manifest.provider,
    repository: manifest.repository,
    ref: manifest.ref,
    results,
  };
}
