/**
 * Rayfin registration layer for the Fabric App backend.
 *
 * Each `udf.func` keeps its inline parameter list and `RayfinContext` audience
 * type here, because the Rayfin metadata generator (runtimemetadata.json, types.ts)
 * reads them from this file. The behaviour lives in the feature modules:
 *
 * - intake/      browser upload validation and OneLake staging
 * - sharepoint/  SharePoint folder import through Microsoft Graph
 * - notebook/    assessment notebook jobs, job handles and operator checks
 * - deployment/  CI deployment preview/dispatch and confirmation tokens
 * - http/        Fabric/OneLake/Graph fetch, Fabric REST client, error helpers
 * - validation/  shared input validators
 */
import {
  AudienceType,
  type RayfinContext,
  UserDataFunctions,
} from "@microsoft/fabric-user-data-functions";

import * as deployment from "./deployment/handlers.js";
import type {
  DeploymentConfiguration,
  DeploymentDispatchResult,
  DeploymentPreview,
} from "./deployment/types.js";
import * as intake from "./intake/handlers.js";
import type { IntakeResult, UploadResult } from "./intake/onelake.js";
import * as notebook from "./notebook/assessment-jobs.js";
import type { StartResult, StatusResult } from "./notebook/assessment-jobs.js";
import { importSharePointFolder } from "./sharepoint/import.js";

export { requireStrongConfirmationKey } from "./deployment/confirmation-token.js";
export { artifactPathFor } from "./deployment/selections.js";
export { clientSafeErrorMessage, responseError } from "./http/errors.js";
export { uploadFile } from "./intake/onelake.js";
export { decodeUploadContent, validateFileSignature } from "./intake/upload-content.js";
export { isNotebookJobInstanceId, sanitizeFailureReason } from "./notebook/assessment-jobs.js";
export {
  downloadGraphContent,
  resolveSharePointFolder,
  validateSharePointUrl,
} from "./sharepoint/graph.js";
export { parseInputPath, parseRelativeFilePath } from "./validation/paths.js";
export { parseSourceFamily } from "./validation/source-family.js";
export { parseWorkflowMetadata } from "./validation/workflow-metadata.js";

type ExternalContext = RayfinContext<
  Record<string, unknown>,
  AudienceType.Fabric | AudienceType.Storage
>;
type SharePointContext = RayfinContext<
  Record<string, unknown>,
  AudienceType.Storage | "https://graph.microsoft.com"
>;

const udf = new UserDataFunctions();

udf.func(
  "uploadWorkflow",
  async (
    fileName: string,
    contentBase64: string,
    inputFolder: string,
    relativePath: string,
    sourceFamily: string,
    ctx: ExternalContext,
  ): Promise<UploadResult> =>
    intake.uploadWorkflow(fileName, contentBase64, inputFolder, relativePath, sourceFamily, ctx),
  [],
);

udf.func(
  "importSharePointFolder",
  async (
    folderUrl: string,
    inputFolder: string,
    sourceFamily: string,
    ctx: SharePointContext,
  ): Promise<IntakeResult> => importSharePointFolder(folderUrl, inputFolder, sourceFamily, ctx),
  [],
);

udf.func(
  "inspectOneLakeFolder",
  async (
    inputPath: string,
    sourceFamily: string,
    ctx: ExternalContext,
  ): Promise<IntakeResult> => intake.inspectOneLakeFolder(inputPath, sourceFamily, ctx),
  [],
);

udf.func(
  "getDeploymentConfiguration",
  async (ctx: ExternalContext): Promise<DeploymentConfiguration> =>
    deployment.getDeploymentConfiguration(ctx),
  [],
);

udf.func(
  "previewDeployment",
  async (
    providerValue: string,
    repositoryUrl: string,
    refValue: string,
    conflictBehaviorValue: string,
    selectionsJson: string,
    ctx: ExternalContext,
  ): Promise<DeploymentPreview> =>
    deployment.previewDeployment(
      providerValue,
      repositoryUrl,
      refValue,
      conflictBehaviorValue,
      selectionsJson,
      ctx,
    ),
  [],
);

udf.func(
  "dispatchDeployment",
  async (
    confirmationToken: string,
    ctx: ExternalContext,
  ): Promise<DeploymentDispatchResult> => deployment.dispatchDeployment(confirmationToken, ctx),
  [],
);

udf.func(
  "startAssessment",
  async (
    inputPath: string,
    sourceFamily: string,
    businessDomain: string,
    businessOwner: string,
    workflowMetadataJson: string,
    ctx: ExternalContext,
  ): Promise<StartResult> =>
    notebook.startAssessmentNotebook(
      inputPath,
      false,
      sourceFamily,
      businessDomain,
      businessOwner,
      workflowMetadataJson,
      ctx,
    ),
  [],
);

udf.func(
  "startFabricFit",
  async (inputPath: string, ctx: ExternalContext): Promise<StartResult> =>
    notebook.startAssessmentNotebook(inputPath, true, "auto", "", "", "[]", ctx),
  [],
);

udf.func(
  "cancelAssessment",
  async (jobInstanceId: string, ctx: ExternalContext): Promise<{ status: string }> =>
    notebook.cancelAssessment(jobInstanceId, ctx),
  [],
);

udf.func(
  "getAssessmentStatus",
  async (jobInstanceId: string, ctx: ExternalContext): Promise<StatusResult> =>
    notebook.getAssessmentStatus(jobInstanceId, ctx),
  [],
);
