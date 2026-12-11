import {
  AudienceType,
  type RayfinContext,
  UserDataFunctions,
  UserThrownError,
} from "@microsoft/fabric-user-data-functions";
import { createHmac, randomUUID, timingSafeEqual } from "node:crypto";

import {
  isDeploymentOperator,
  requireDeploymentOperator,
  requireMatchingDeploymentOperator,
} from "./deployment-auth.js";

type ExternalContext = RayfinContext<
  Record<string, unknown>,
  AudienceType.Fabric | AudienceType.Storage
>;
type SharePointContext = RayfinContext<
  Record<string, unknown>,
  AudienceType.Storage | "https://graph.microsoft.com"
>;

interface UploadResult {
  fileName: string;
  inputPath: string;
  size: number;
}

interface IntakeResult {
  files: UploadResult[];
  inputPath: string;
}

type SourceFamily = "alteryx" | "informatica" | "databricks";

interface WorkflowMetadata {
  workflowPath: string;
  businessDomain: string;
  businessOwner: string;
}

interface StartResult {
  jobInstanceId: string;
  statusUrl: string;
}

interface StatusResult {
  status: string;
  startTimeUtc?: string;
  endTimeUtc?: string;
  exitValue?: string;
  failureReason?: unknown;
}

type DeploymentProvider = "github" | "gitlab";
type ConflictBehavior = "Fail" | "Skip" | "Update";
type DeploymentTarget = "notebook" | "dataflow" | "pipeline" | "bundle";

interface DeploymentSelectionInput {
  workflowPath: string;
  sourcePlatform: string;
  nativeId: string;
  recommendedTarget: string;
  target?: DeploymentTarget;
}

interface DeploymentSelection {
  workflowPath: string;
  artifactPath: string;
  target: DeploymentTarget;
}

interface DeploymentManifest {
  version: 2;
  operatorId: string;
  provider: DeploymentProvider;
  repository: string;
  ref: string;
  conflictBehavior: ConflictBehavior;
  selections: DeploymentSelection[];
  expiresAt: string;
}

interface DeploymentPreview {
  manifest: Omit<DeploymentManifest, "operatorId">;
  confirmationToken: string;
}

interface DeploymentDispatchItem {
  workflowPath: string;
  artifactPath: string;
  target: DeploymentTarget;
  status: "dispatched" | "failed";
  deploymentId?: string;
  runUrl?: string;
  error?: string;
}

interface DeploymentDispatchResult {
  provider: DeploymentProvider;
  repository: string;
  ref: string;
  results: DeploymentDispatchItem[];
}

interface DeploymentConfiguration {
  githubConfigured: boolean;
  gitlabConfigured: boolean;
  deploymentAuthorized: boolean;
  callerId: string;
}

const udf = new UserDataFunctions();
const maxUploadBytes = 10 * 1024 * 1024;
const maxBatchBytes = 100 * 1024 * 1024;
const maxBatchFiles = 100;
const graphAudience = "https://graph.microsoft.com" as const;
const allowedFileName = /\.(yxmd|yxmc|yxwz|yxzp|xml|zip|json|xlsx)$/i;
const allowedFolder = /^[a-z0-9][a-z0-9-]{0,63}$/;
const allowedJobId = /^[0-9a-f]{8}-[0-9a-f-]{27}$/i;
const sourceFamilies = new Set<SourceFamily>(["alteryx", "informatica", "databricks"]);

udf.func(
  "uploadWorkflow",
  async (
    fileName: string,
    contentBase64: string,
    inputFolder: string,
    relativePath: string,
    sourceFamily: string,
    ctx: ExternalContext,
  ): Promise<UploadResult> => {
    if (!isSafePathSegment(fileName) || !allowedFileName.test(fileName)) {
      throw new UserThrownError("Use a supported workflow file name without path segments.");
    }
    if (!allowedFolder.test(inputFolder)) {
      throw new UserThrownError("The intake folder name is invalid.");
    }
    if (!/^[A-Za-z0-9+/]*={0,2}$/.test(contentBase64)) {
      throw new UserThrownError("The uploaded file content is not valid base64.");
    }
    const selectedSourceFamily = parseSourceFamily(sourceFamily);
    const safeRelativePath = parseRelativeFilePath(relativePath || fileName);
    if (safeRelativePath.split("/").at(-1) !== fileName) {
      throw new UserThrownError("The relative upload path must end with the file name.");
    }
    validateSourceFamilyFile(fileName, selectedSourceFamily);

    const bytes = Buffer.from(contentBase64, "base64");
    if (bytes.length === 0 || bytes.length > maxUploadBytes) {
      throw new UserThrownError("Each workflow file must be between 1 byte and 10 MiB.");
    }

    const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
    const lakehouseId = requiredSecret(ctx, "FABRIC_LAKEHOUSE_ID");
    const storageToken = ctx.Tokens.Storage;
    const inputPath = `app-intake/${inputFolder}`;
    const filePath = `Files/${inputPath}/${safeRelativePath}`;
    const baseUrl = `https://onelake.dfs.fabric.microsoft.com/${workspaceId}/${lakehouseId}`;
    const headers = {
      Authorization: `Bearer ${storageToken}`,
      "x-ms-version": "2023-11-03",
    };

    await ensureDirectory(baseUrl, "Files/app-intake", headers);
    await ensureDirectory(baseUrl, `Files/${inputPath}`, headers);
    await ensureParentDirectories(baseUrl, `Files/${inputPath}`, safeRelativePath, headers);
    await uploadFile(baseUrl, filePath, bytes, headers);

    return { fileName: safeRelativePath, inputPath, size: bytes.length };
  },
  [],
);

udf.func(
  "importSharePointFolder",
  async (
    folderUrl: string,
    inputFolder: string,
    sourceFamily: string,
    ctx: SharePointContext,
  ): Promise<IntakeResult> => {
    if (!allowedFolder.test(inputFolder)) {
      throw new UserThrownError("The intake folder name is invalid.");
    }
    const selectedSourceFamily = parseSourceFamily(sourceFamily);
    const normalizedUrl = validateSharePointUrl(folderUrl);
    const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
    const lakehouseId = requiredSecret(ctx, "FABRIC_LAKEHOUSE_ID");
    const inputPath = `app-intake/${inputFolder}`;
    const baseUrl = `https://onelake.dfs.fabric.microsoft.com/${workspaceId}/${lakehouseId}`;
    const storageHeaders = {
      Authorization: `Bearer ${ctx.Tokens.Storage}`,
      "x-ms-version": "2023-11-03",
    };
    const graphHeaders = {
      Authorization: `Bearer ${ctx.Tokens[graphAudience]}`,
      Accept: "application/json",
    };

    await ensureDirectory(baseUrl, "Files/app-intake", storageHeaders);
    await ensureDirectory(baseUrl, `Files/${inputPath}`, storageHeaders);
    const files = await importSharePointTree(
      normalizedUrl,
      selectedSourceFamily,
      inputPath,
      baseUrl,
      graphHeaders,
      storageHeaders,
    );
    return { files, inputPath };
  },
  [],
);

udf.func(
  "inspectOneLakeFolder",
  async (
    inputPath: string,
    sourceFamily: string,
    ctx: ExternalContext,
  ): Promise<IntakeResult> => {
    const safeInputPath = parseInputPath(inputPath);
    const selectedSourceFamily = parseSourceFamily(sourceFamily);
    const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
    const lakehouseId = requiredSecret(ctx, "FABRIC_LAKEHOUSE_ID");
    const baseUrl = `https://onelake.dfs.fabric.microsoft.com/${workspaceId}/${lakehouseId}`;
    const headers = {
      Authorization: `Bearer ${ctx.Tokens.Storage}`,
      "x-ms-version": "2023-11-03",
    };
    const files = await listOneLakeFiles(
      baseUrl,
      safeInputPath,
      selectedSourceFamily,
      headers,
    );
    return { files, inputPath: safeInputPath };
  },
  [],
);

udf.func(
  "getDeploymentConfiguration",
  async (ctx: ExternalContext): Promise<DeploymentConfiguration> => {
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
      callerId,
    };
  },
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
  ): Promise<DeploymentPreview> => {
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
      version: 2,
      operatorId,
      provider,
      repository,
      ref,
      conflictBehavior,
      selections,
      expiresAt: new Date(Date.now() + 10 * 60_000).toISOString(),
    };

    return {
      manifest: publicDeploymentManifest(manifest),
      confirmationToken: signManifest(
        manifest,
        requiredSecret(ctx, "DEPLOYMENT_CONFIRMATION_KEY"),
      ),
    };
  },
  [],
);

udf.func(
  "dispatchDeployment",
  async (
    confirmationToken: string,
    ctx: ExternalContext,
  ): Promise<DeploymentDispatchResult> => {
    const operatorId = requireDeploymentOperator(
      ctx.user.id,
      ctx.getSecret("DEPLOYMENT_OPERATOR_IDS"),
    );
    const manifest = verifyManifest(
      confirmationToken,
      requiredSecret(ctx, "DEPLOYMENT_CONFIRMATION_KEY"),
    );
    requireMatchingDeploymentOperator(manifest.operatorId, operatorId);
    if (Date.parse(manifest.expiresAt) <= Date.now()) {
      throw new UserThrownError("The deployment preview expired. Preview the manifest again.");
    }

    const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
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
          error: reason instanceof Error ? reason.message : String(reason),
        });
      }
    }

    return {
      provider: manifest.provider,
      repository: manifest.repository,
      ref: manifest.ref,
      results,
    };
  },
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
  ): Promise<StartResult> => {
    return startAssessmentNotebook(
      inputPath,
      false,
      sourceFamily,
      businessDomain,
      businessOwner,
      workflowMetadataJson,
      ctx,
    );
  },
  [],
);

udf.func(
  "startFabricFit",
  async (inputPath: string, ctx: ExternalContext): Promise<StartResult> => {
    return startAssessmentNotebook(inputPath, true, "auto", "", "", "[]", ctx);
  },
  [],
);

udf.func(
  "cancelAssessment",
  async (jobInstanceId: string, ctx: ExternalContext): Promise<{ status: string }> => {
    if (!allowedJobId.test(jobInstanceId)) {
      throw new UserThrownError("The notebook job instance ID is invalid.");
    }

    const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
    const notebookId = requiredSecret(ctx, "FABRIC_NOTEBOOK_ID");
    const response = await fetch(
      `https://api.fabric.microsoft.com/v1/workspaces/${workspaceId}/items/${notebookId}/jobs/instances/${jobInstanceId}/cancel`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${ctx.Tokens.Fabric}`,
          "Content-Type": "application/json",
          "x-ms-fabric-skill": "spark-cli",
        },
        body: "{}",
      },
    );
    if (!response.ok) {
      throw await responseError("Fabric could not cancel the notebook run", response);
    }
    return { status: "Cancelling" };
  },
  [],
);

udf.func(
  "getAssessmentStatus",
  async (jobInstanceId: string, ctx: ExternalContext): Promise<StatusResult> => {
    if (!allowedJobId.test(jobInstanceId)) {
      throw new UserThrownError("The notebook job instance ID is invalid.");
    }

    const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
    const notebookId = requiredSecret(ctx, "FABRIC_NOTEBOOK_ID");
    const response = await fetch(
      `https://api.fabric.microsoft.com/v1/workspaces/${workspaceId}/notebooks/${notebookId}/jobs/execute/instances/${jobInstanceId}?beta=true`,
      {
        headers: {
          Authorization: `Bearer ${ctx.Tokens.Fabric}`,
          "x-ms-fabric-skill": "spark-cli",
        },
      },
    );
    if (!response.ok) {
      throw await responseError("Fabric could not read the notebook run", response);
    }

    const result = (await response.json()) as StatusResult;
    return {
      status: result.status,
      startTimeUtc: result.startTimeUtc,
      endTimeUtc: result.endTimeUtc,
      exitValue: result.exitValue,
      failureReason: result.failureReason,
    };
  },
  [],
);

async function startAssessmentNotebook(
  inputPath: string,
  confirmFabricFit: boolean,
  sourceFamilyValue: string,
  businessDomain: string,
  businessOwner: string,
  workflowMetadataJson: string,
  ctx: ExternalContext,
): Promise<StartResult> {
  const safeInputPath = parseInputPath(inputPath);
  const sourceFamily =
    sourceFamilyValue === "auto"
      ? "auto"
      : parseSourceFamily(sourceFamilyValue);
  if (businessDomain.length > 256 || businessOwner.length > 256) {
    throw new UserThrownError("Business Domain and Owner must not exceed 256 characters.");
  }
  const workflowMetadata = parseWorkflowMetadata(workflowMetadataJson);

  const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
  const notebookId = requiredSecret(ctx, "FABRIC_NOTEBOOK_ID");
  const response = await fetch(
    `https://api.fabric.microsoft.com/v1/workspaces/${workspaceId}/notebooks/${notebookId}/jobs/execute/instances?beta=false`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${ctx.Tokens.Fabric}`,
        "Content-Type": "application/json",
        "x-ms-fabric-skill": "spark-cli",
      },
      body: JSON.stringify({
        parameters: [
          { name: "INPUT_PATH", value: safeInputPath, type: "Text" },
          { name: "SOURCE_FAMILY", value: sourceFamily, type: "Text" },
          { name: "DEFAULT_BUSINESS_DOMAIN", value: businessDomain.trim(), type: "Text" },
          { name: "DEFAULT_BUSINESS_OWNER", value: businessOwner.trim(), type: "Text" },
          {
            name: "WORKFLOW_METADATA_JSON",
            value: JSON.stringify(workflowMetadata),
            type: "Text",
          },
          { name: "CONFIRM_ASSESSMENT", value: true, type: "Boolean" },
          { name: "CONFIRM_FABRIC_FIT", value: confirmFabricFit, type: "Boolean" },
          { name: "PERSIST_DELTA_TABLES", value: true, type: "Boolean" },
          { name: "WRITE_REPORTS", value: false, type: "Boolean" },
        ],
      }),
    },
  );
  if (response.status !== 202) {
    throw await responseError("Fabric rejected the notebook run", response);
  }

  const statusUrl = response.headers.get("Location");
  if (!statusUrl) {
    throw new UserThrownError("Fabric accepted the run without returning a status URL.");
  }
  const jobInstanceId = new URL(statusUrl).pathname.split("/").filter(Boolean).at(-1);
  if (!jobInstanceId || !allowedJobId.test(jobInstanceId)) {
    throw new UserThrownError("Fabric returned an invalid notebook job instance ID.");
  }

  return { jobInstanceId, statusUrl };
}

function requiredSecret(
  ctx: { getSecret(name: string): string | undefined },
  name: string,
): string {
  const value = ctx.getSecret(name);
  if (!value) {
    throw new UserThrownError(`The deployed app is missing the ${name} configuration.`);
  }
  return value;
}

export function parseSourceFamily(value: string): SourceFamily {
  if (!sourceFamilies.has(value as SourceFamily)) {
    throw new UserThrownError("Choose Alteryx, Informatica, or Databricks.");
  }
  return value as SourceFamily;
}

function sourceFamilyForFile(fileName: string): SourceFamily | null {
  const extension = fileName.toLowerCase().split(".").at(-1);
  if (["yxmd", "yxmc", "yxwz", "yxzp"].includes(extension ?? "")) return "alteryx";
  if (["xml", "json", "zip"].includes(extension ?? "")) return "informatica";
  if (extension === "xlsx") return "databricks";
  return null;
}

function validateSourceFamilyFile(fileName: string, sourceFamily: SourceFamily): void {
  const actualFamily = sourceFamilyForFile(fileName);
  if (actualFamily !== sourceFamily) {
    throw new UserThrownError(
      `${fileName} does not match the selected ${sourceFamily} source family.`,
    );
  }
}

export function parseRelativeFilePath(value: string): string {
  const normalized = parseRelativePath(value);
  const fileName = normalized.split("/").at(-1);
  if (!fileName || !allowedFileName.test(fileName)) {
    throw new UserThrownError("The relative upload path must end with a supported file.");
  }
  return normalized;
}

function parseRelativePath(value: string): string {
  const normalized = value.trim().replaceAll("\\", "/");
  if (!normalized || normalized.length > 512 || normalized.startsWith("/")) {
    throw new UserThrownError("The relative upload path is invalid.");
  }
  const segments = normalized.split("/");
  if (
    segments.some(
      (segment) =>
        !segment ||
        segment === "." ||
        segment === ".." ||
        !isSafePathSegment(segment),
    )
  ) {
    throw new UserThrownError("The relative upload path contains an invalid segment.");
  }
  return segments.join("/");
}

export function parseInputPath(value: string): string {
  const normalized = value.trim().replaceAll("\\", "/").replace(/^Files\//i, "");
  if (!normalized || normalized.length > 512 || normalized.startsWith("/")) {
    throw new UserThrownError("Enter a path relative to the Lakehouse Files root.");
  }
  const segments = normalized.split("/");
  if (
    segments.some(
      (segment) =>
        !segment ||
        segment === "." ||
        segment === ".." ||
        !isSafePathSegment(segment),
    )
  ) {
    throw new UserThrownError("The Lakehouse path contains an invalid segment.");
  }
  return segments.join("/");
}

function isSafePathSegment(value: string): boolean {
  return (
    value.length > 0 &&
    value.length <= 200 &&
    value.trim() === value &&
    ![...value].some((character) => character.charCodeAt(0) < 32) &&
    !/["<>:\\|?*]/.test(value)
  );
}

export function parseWorkflowMetadata(value: string): WorkflowMetadata[] {
  let parsed: unknown;
  try {
    parsed = JSON.parse(value || "[]");
  } catch {
    throw new UserThrownError("Workflow metadata is not valid JSON.");
  }
  if (!Array.isArray(parsed) || parsed.length > 1_000) {
    throw new UserThrownError("Workflow metadata must contain at most 1,000 entries.");
  }
  const seen = new Set<string>();
  return parsed.map((entry): WorkflowMetadata => {
    if (!entry || typeof entry !== "object") {
      throw new UserThrownError("A workflow metadata entry is invalid.");
    }
    const record = entry as Record<string, unknown>;
    const workflowPath =
      typeof record.workflowPath === "string" ? record.workflowPath.trim() : "";
    const businessDomain =
      typeof record.businessDomain === "string" ? record.businessDomain.trim() : "";
    const businessOwner =
      typeof record.businessOwner === "string" ? record.businessOwner.trim() : "";
    if (
      !workflowPath ||
      workflowPath.length > 512 ||
      [...workflowPath].some((character) => character.charCodeAt(0) < 32) ||
      businessDomain.length > 256 ||
      businessOwner.length > 256
    ) {
      throw new UserThrownError("A workflow metadata entry exceeds its allowed bounds.");
    }
    const key = workflowPath.toLowerCase();
    if (seen.has(key)) {
      throw new UserThrownError(`Workflow metadata contains duplicate key: ${workflowPath}`);
    }
    seen.add(key);
    return { workflowPath, businessDomain, businessOwner };
  });
}

async function ensureParentDirectories(
  baseUrl: string,
  rootPath: string,
  relativePath: string,
  headers: Record<string, string>,
): Promise<void> {
  const segments = relativePath.split("/").slice(0, -1);
  let current = rootPath;
  for (const segment of segments) {
    current += `/${segment}`;
    await ensureDirectory(baseUrl, current, headers);
  }
}

async function ensureDirectory(
  baseUrl: string,
  directoryPath: string,
  headers: Record<string, string>,
): Promise<void> {
  const response = await fetch(`${baseUrl}/${encodePath(directoryPath)}?resource=directory`, {
    method: "PUT",
    headers,
  });
  if (!response.ok && response.status !== 409) {
    throw await responseError("OneLake could not create the intake directory", response);
  }
}

async function uploadFile(
  baseUrl: string,
  filePath: string,
  bytes: Buffer,
  headers: Record<string, string>,
): Promise<void> {
  const url = `${baseUrl}/${encodePath(filePath)}`;
  const uploadBody = new Uint8Array(bytes.length);
  uploadBody.set(bytes);
  const create = await fetch(`${url}?resource=file`, {
    method: "PUT",
    headers: { ...headers, "If-None-Match": "*" },
  });
  if (!create.ok) {
    throw await responseError("OneLake could not create the workflow file", create);
  }

  const append = await fetch(`${url}?action=append&position=0`, {
    method: "PATCH",
    headers: { ...headers, "Content-Type": "application/octet-stream" },
    body: uploadBody.buffer,
  });
  if (!append.ok) {
    throw await responseError("OneLake could not upload the workflow file", append);
  }

  const flush = await fetch(`${url}?action=flush&position=${bytes.length}`, {
    method: "PATCH",
    headers,
  });
  if (!flush.ok) {
    throw await responseError("OneLake could not finalize the workflow file", flush);
  }
}

export function validateSharePointUrl(value: string): string {
  const normalized = value.trim();
  let url: URL;
  try {
    url = new URL(normalized);
  } catch {
    throw new UserThrownError("Enter a valid SharePoint folder URL.");
  }
  if (
    normalized.length > 2_048 ||
    url.protocol !== "https:" ||
    url.username ||
    url.password ||
    !url.hostname.toLowerCase().endsWith(".sharepoint.com")
  ) {
    throw new UserThrownError("Use an HTTPS folder URL on your SharePoint tenant.");
  }
  return normalized;
}

async function importSharePointTree(
  folderUrl: string,
  sourceFamily: SourceFamily,
  inputPath: string,
  oneLakeBaseUrl: string,
  graphHeaders: Record<string, string>,
  storageHeaders: Record<string, string>,
): Promise<UploadResult[]> {
  const { rootItem, driveId } = await resolveSharePointFolder(
    folderUrl,
    graphHeaders,
  );
  const rootId = graphText(rootItem, "id", "SharePoint did not return the folder ID.");
  if (!isRecord(rootItem.folder)) {
    throw new UserThrownError("The SharePoint URL must identify a folder.");
  }
  const queue: Array<{ folderId: string; relativeFolder: string }> = [
    { folderId: rootId, relativeFolder: "" },
  ];
  const files: UploadResult[] = [];
  let totalBytes = 0;

  while (queue.length) {
    const current = queue.shift();
    if (!current) break;
    let nextUrl: string | null =
      `https://graph.microsoft.com/v1.0/drives/${encodeURIComponent(driveId)}` +
      `/items/${encodeURIComponent(current.folderId)}/children` +
      "?$select=id,name,size,file,folder,parentReference,remoteItem";
    while (nextUrl) {
      const page = await graphJson(nextUrl, graphHeaders);
      if (!Array.isArray(page.value)) {
        throw new UserThrownError("Microsoft Graph returned an invalid folder listing.");
      }
      for (const rawItem of page.value) {
        if (!isRecord(rawItem)) {
          throw new UserThrownError("Microsoft Graph returned an invalid folder item.");
        }
        const item = remoteGraphItem(rawItem);
        const name = graphText(
          item,
          "name",
          "Microsoft Graph returned a folder item without a name.",
        );
        const relativePath = parseGraphRelativePath(current.relativeFolder, name);
        if (isRecord(item.folder)) {
          queue.push({
            folderId: graphText(
              item,
              "id",
              "Microsoft Graph returned a folder without an ID.",
            ),
            relativeFolder: relativePath,
          });
          continue;
        }
        if (!isRecord(item.file)) continue;
        const actualFamily = sourceFamilyForFile(name);
        if (actualFamily === null) continue;
        validateSourceFamilyFile(name, sourceFamily);
        if (files.length >= maxBatchFiles) {
          throw new UserThrownError(
            `The SharePoint folder exceeds the ${maxBatchFiles} file intake limit.`,
          );
        }
        const declaredSize = item.size;
        if (
          typeof declaredSize !== "number" ||
          !Number.isSafeInteger(declaredSize) ||
          declaredSize <= 0 ||
          declaredSize > maxUploadBytes
        ) {
          throw new UserThrownError(
            `${relativePath} must be between 1 byte and 10 MiB.`,
          );
        }
        if (totalBytes + declaredSize > maxBatchBytes) {
          throw new UserThrownError("The SharePoint folder exceeds the 100 MiB limit.");
        }
        const itemId = graphText(item, "id", "SharePoint did not return a file ID.");
        const contentResponse = await fetch(
          `https://graph.microsoft.com/v1.0/drives/${encodeURIComponent(driveId)}` +
            `/items/${encodeURIComponent(itemId)}/content`,
          { headers: graphHeaders, redirect: "follow" },
        );
        if (!contentResponse.ok) {
          throw await responseError(
            `Microsoft Graph could not download ${relativePath}`,
            contentResponse,
          );
        }
        const bytes = Buffer.from(await contentResponse.arrayBuffer());
        if (bytes.length !== declaredSize || bytes.length > maxUploadBytes) {
          throw new UserThrownError(
            `${relativePath} changed size or exceeded the 10 MiB limit during download.`,
          );
        }
        await ensureParentDirectories(
          oneLakeBaseUrl,
          `Files/${inputPath}`,
          relativePath,
          storageHeaders,
        );
        await uploadFile(
          oneLakeBaseUrl,
          `Files/${inputPath}/${relativePath}`,
          bytes,
          storageHeaders,
        );
        totalBytes += bytes.length;
        files.push({ fileName: relativePath, inputPath, size: bytes.length });
      }
      const nextLink = page["@odata.nextLink"];
      if (nextLink === undefined) {
        nextUrl = null;
      } else if (
        typeof nextLink === "string" &&
        nextLink.startsWith("https://graph.microsoft.com/v1.0/")
      ) {
        nextUrl = nextLink;
      } else {
        throw new UserThrownError("Microsoft Graph returned an untrusted paging link.");
      }
    }
  }
  if (!files.length) {
    throw new UserThrownError(
      `The SharePoint folder contains no supported ${sourceFamily} files.`,
    );
  }
  return files;
}

export async function resolveSharePointFolder(
  folderUrl: string,
  graphHeaders: Record<string, string>,
): Promise<{ rootItem: Record<string, unknown>; driveId: string }> {
  const parsed = new URL(folderUrl);
  const requestedPath = parsed.searchParams.get("id") || parsed.pathname;
  const decodedPath = decodeURIComponent(requestedPath);
  const decodedSegments = decodedPath
    .split("/")
    .filter(Boolean);
  const siteIndex = decodedSegments.findIndex(
    (segment) =>
      segment.toLowerCase() === "sites" || segment.toLowerCase() === "teams",
  );
  if (siteIndex >= 0 && !decodedSegments[siteIndex + 1]) {
    throw new UserThrownError("The SharePoint site URL is incomplete.");
  }
  if (
    siteIndex < 0 &&
    decodedSegments.some((segment) => segment.startsWith(":"))
  ) {
    throw new UserThrownError(
      "Use a direct SharePoint folder address, not a sharing link.",
    );
  }
  const sitePath =
    siteIndex >= 0
      ? decodedSegments.slice(siteIndex, siteIndex + 2).join("/")
      : "";
  const siteUrl = sitePath
    ? `https://graph.microsoft.com/v1.0/sites/${encodeURIComponent(parsed.hostname)}` +
      `:/${encodePath(sitePath)}?$select=id,webUrl`
    : `https://graph.microsoft.com/v1.0/sites/${encodeURIComponent(parsed.hostname)}` +
      "?$select=id,webUrl";
  const site = await graphJson(siteUrl, graphHeaders);
  const siteId = graphText(site, "id", "Microsoft Graph did not return the site ID.");
  const drives = await graphJson(
    `https://graph.microsoft.com/v1.0/sites/${encodeURIComponent(siteId)}` +
      "/drives?$select=id,name,webUrl",
    graphHeaders,
  );
  if (!Array.isArray(drives.value)) {
    throw new UserThrownError("Microsoft Graph returned an invalid document library list.");
  }
  const normalizedFolderPath = decodedPath
    .replace(/\/+$/, "")
    .toLowerCase();
  const matchingDrive = drives.value
    .filter(isRecord)
    .map((drive) => ({
      drive,
      path:
        typeof drive.webUrl === "string"
          ? decodeURIComponent(new URL(drive.webUrl).pathname)
              .replace(/\/+$/, "")
              .toLowerCase()
          : "",
    }))
    .filter(
      ({ path }) =>
        path &&
        (normalizedFolderPath === path ||
          normalizedFolderPath.startsWith(`${path}/`)),
    )
    .sort((left, right) => right.path.length - left.path.length)[0];
  if (!matchingDrive) {
    throw new UserThrownError(
      "The SharePoint folder URL does not match an accessible document library.",
    );
  }
  const driveId = graphText(
    matchingDrive.drive,
    "id",
    "Microsoft Graph did not return the document library ID.",
  );
  const relativePath = decodedPath
    .replace(/\/+$/, "")
    .slice(matchingDrive.path.length)
    .replace(/^\/+/, "");
  const itemUrl = relativePath
    ? `https://graph.microsoft.com/v1.0/drives/${encodeURIComponent(driveId)}` +
      `/root:/${encodePath(relativePath)}?$select=id,name,folder,parentReference`
    : `https://graph.microsoft.com/v1.0/drives/${encodeURIComponent(driveId)}` +
      "/root?$select=id,name,folder,parentReference";
  const rootItem = await graphJson(itemUrl, graphHeaders);
  return { rootItem, driveId };
}

function parseGraphRelativePath(parent: string, name: string): string {
  return parseRelativePath(parent ? `${parent}/${name}` : name);
}

function remoteGraphItem(item: Record<string, unknown>): Record<string, unknown> {
  return isRecord(item.remoteItem) ? item.remoteItem : item;
}

function graphText(
  item: Record<string, unknown>,
  key: string,
  message: string,
): string {
  const value = item[key];
  if (typeof value !== "string" || !value) {
    throw new UserThrownError(message);
  }
  return value;
}

async function graphJson(
  url: string,
  headers: Record<string, string>,
): Promise<Record<string, unknown>> {
  const response = await fetch(url, { headers });
  if (!response.ok) {
    throw await responseError("Microsoft Graph could not read the SharePoint folder", response);
  }
  const payload: unknown = await response.json();
  if (!isRecord(payload)) {
    throw new UserThrownError("Microsoft Graph returned an invalid response.");
  }
  return payload;
}

async function listOneLakeFiles(
  baseUrl: string,
  inputPath: string,
  sourceFamily: SourceFamily,
  headers: Record<string, string>,
): Promise<UploadResult[]> {
  const query = new URLSearchParams({
    resource: "filesystem",
    directory: `Files/${inputPath}`,
    recursive: "true",
    maxResults: "1001",
  });
  const response = await fetch(`${baseUrl}?${query.toString()}`, { headers });
  if (!response.ok) {
    throw await responseError("OneLake could not inspect the intake folder", response);
  }
  if (response.headers.get("x-ms-continuation")) {
    throw new UserThrownError(
      "The OneLake folder exceeds the 1,000-entry preview limit.",
    );
  }
  const payload: unknown = await response.json();
  if (!isRecord(payload) || !Array.isArray(payload.paths)) {
    throw new UserThrownError("OneLake returned an invalid folder listing.");
  }
  const prefix = `Files/${inputPath}/`;
  const files: UploadResult[] = [];
  for (const rawPath of payload.paths) {
    if (
      !isRecord(rawPath) ||
      rawPath.isDirectory === true ||
      rawPath.isDirectory === "true"
    ) {
      continue;
    }
    const fullName = typeof rawPath.name === "string" ? rawPath.name : "";
    if (!fullName.startsWith(prefix)) continue;
    const relativePath = fullName.slice(prefix.length);
    const fileName = relativePath.split("/").at(-1) ?? "";
    const actualFamily = sourceFamilyForFile(fileName);
    if (actualFamily === null) continue;
    validateSourceFamilyFile(fileName, sourceFamily);
    const size = Number(rawPath.contentLength);
    if (!Number.isSafeInteger(size) || size <= 0 || size > 100 * 1024 * 1024) {
      throw new UserThrownError(
        `${relativePath} must be between 1 byte and 100 MiB.`,
      );
    }
    files.push({ fileName: relativePath, inputPath, size });
  }
  if (!files.length) {
    throw new UserThrownError(
      `The OneLake folder contains no supported ${sourceFamily} files.`,
    );
  }
  return files;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function encodePath(value: string): string {
  return value.split("/").map(encodeURIComponent).join("/");
}

async function responseError(prefix: string, response: Response): Promise<Error> {
  const detail = (await response.text())
    .replace(/\bBearer\s+[A-Za-z0-9._~-]+/gi, "Bearer [redacted]")
    .slice(0, 300);
  return new UserThrownError(`${prefix} (${response.status}): ${detail || response.statusText}`);
}

function parseProvider(value: string): DeploymentProvider {
  if (value !== "github" && value !== "gitlab") {
    throw new UserThrownError("Choose GitHub Actions or GitLab CI.");
  }
  return value;
}

function parseConflictBehavior(value: string): ConflictBehavior {
  if (value !== "Fail" && value !== "Skip" && value !== "Update") {
    throw new UserThrownError("Choose a supported conflict behavior.");
  }
  return value;
}

function parseDeploymentSelections(value: string): DeploymentSelection[] {
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    throw new UserThrownError("The selected workflow manifest is not valid JSON.");
  }
  if (!Array.isArray(parsed) || parsed.length === 0 || parsed.length > 10) {
    throw new UserThrownError("Select between one and ten ready workflows.");
  }

  return parsed.map((item): DeploymentSelection => {
    if (!isDeploymentSelectionInput(item)) {
      throw new UserThrownError("A selected workflow has invalid deployment metadata.");
    }
    const target = resolveSelectionTarget(item.recommendedTarget, item.target);
    return {
      workflowPath: item.workflowPath,
      artifactPath: artifactPathFor(
        item.sourcePlatform,
        item.workflowPath,
        item.nativeId,
      ),
      target,
    };
  });
}

function isDeploymentSelectionInput(value: unknown): value is DeploymentSelectionInput {
  if (!value || typeof value !== "object") return false;
  const item = value as Record<string, unknown>;
  const validOptionalTarget =
    item.target === undefined ||
    item.target === "notebook" ||
    item.target === "dataflow" ||
    item.target === "pipeline" ||
    item.target === "bundle";
  return (
    typeof item.workflowPath === "string" &&
    typeof item.sourcePlatform === "string" &&
    typeof item.nativeId === "string" &&
    typeof item.recommendedTarget === "string" &&
    validOptionalTarget
  );
}

function resolveSelectionTarget(
  recommendedTarget: string,
  requestedTarget?: DeploymentTarget,
): DeploymentTarget {
  const allowedByRecommendation: Record<string, readonly DeploymentTarget[]> = {
    "Dataflow Gen2": ["dataflow"],
    "Fabric Notebook": ["notebook"],
    "Fabric Pipeline": ["pipeline"],
    "Mixed Fabric solution": ["bundle", "dataflow", "notebook", "pipeline"],
  };
  const allowed = allowedByRecommendation[recommendedTarget];
  if (!allowed) {
    throw new UserThrownError(`Workflow target ${recommendedTarget || "<empty>"} is not dispatchable.`);
  }
  if (requestedTarget === undefined) {
    return allowed[0];
  }
  if (!allowed.includes(requestedTarget)) {
    throw new UserThrownError(
      `Deployment target ${requestedTarget} is not allowed for ${recommendedTarget}.`,
    );
  }
  return requestedTarget;
}

export function artifactPathFor(
  sourcePlatform: string,
  workflowPath: string,
  nativeId: string,
): string {
  const roots: Record<string, string> = {
    alteryx: "",
    informatica_powercenter: "informatica-powercenter",
    informatica_idmc: "informatica-idmc",
  };
  const root = roots[sourcePlatform];
  if (root === undefined) {
    throw new UserThrownError(`Source platform ${sourcePlatform || "<empty>"} is not dispatchable.`);
  }
  const normalized = workflowPath.replaceAll("\\", "/");
  if (
    normalized.startsWith("/") ||
    normalized.includes("../") ||
    normalized.includes("/./") ||
    !/^[A-Za-z0-9][A-Za-z0-9._ !/-]{0,499}$/.test(normalized)
  ) {
    throw new UserThrownError("A selected workflow path is unsafe.");
  }
  const segments = normalized.split("/").filter(Boolean);
  if (segments.length === 0) {
    throw new UserThrownError("A selected workflow path is empty.");
  }
  const sourceValue =
    sourcePlatform === "alteryx"
      ? normalized
      : nativeId.trim() || normalized.split("!").at(-1) || "";
  const artifactSegments = sourceValue
    .split(/[\\/!]+/)
    .filter(Boolean)
    .map((segment, index, values) => {
      const value =
        index === values.length - 1
          ? segment.replace(/\.[^.]+$/, "")
          : segment;
      return value
        .replace(/[^A-Za-z0-9_-]+/g, "-")
        .replace(/^-+|-+$/g, "")
        .slice(0, 80) || "workflow";
    });
  if (artifactSegments.length === 0) {
    throw new UserThrownError("A selected workflow does not resolve to an artifact path.");
  }
  return [...(root ? [root] : []), ...artifactSegments].join("/");
}

function parseGitHubRepository(repositoryUrl: string): string {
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

function parseGitLabProject(projectUrl: string): { origin: string; project: string } {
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

function validateRef(value: string): string {
  if (!/^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$/.test(value) || value.includes("..")) {
    throw new UserThrownError("The Git ref contains unsupported characters.");
  }
  return value;
}

async function validateGitHubTarget(
  ctx: ExternalContext,
  repository: string,
  requestedRef: string,
): Promise<string> {
  const allowed = parseAllowedList(requiredSecret(ctx, "GITHUB_ALLOWED_REPOSITORIES"));
  if (!allowed.has(repository.toLowerCase())) {
    throw new UserThrownError("The GitHub repository is not in the server allow-list.");
  }
  const token = requiredSecret(ctx, "GITHUB_TOKEN");
  const metadata = await githubRequest(ctx, repository, "", token);
  const defaultBranch = metadata.default_branch;
  if (typeof defaultBranch !== "string" || !defaultBranch) {
    throw new UserThrownError("GitHub did not return the repository default branch.");
  }
  const ref = validateRef(requestedRef || defaultBranch);
  await githubRequest(
    ctx,
    repository,
    `/actions/workflows/${encodeURIComponent("deploy-fabric-artifacts.yml")}`,
    token,
  );
  return ref;
}

async function validateGitLabTarget(
  ctx: ExternalContext,
  projectUrl: string,
  requestedRef: string,
): Promise<string> {
  const { origin, project } = parseGitLabProject(projectUrl);
  const configuredOrigin = ctx.getSecret("GITLAB_BASE_URL") || "https://gitlab.com";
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

async function dispatchGitHub(
  ctx: ExternalContext,
  manifest: DeploymentManifest,
  selection: DeploymentSelection,
  workspaceId: string,
): Promise<DeploymentDispatchItem> {
  const token = requiredSecret(ctx, "GITHUB_TOKEN");
  const deploymentId = randomUUID().replaceAll("-", "");
  await githubRequest(
    ctx,
    manifest.repository,
    `/actions/workflows/${encodeURIComponent("deploy-fabric-artifacts.yml")}/dispatches`,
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
    runUrl: `https://github.com/${manifest.repository}/actions/workflows/deploy-fabric-artifacts.yml`,
  };
}

async function dispatchGitLab(
  ctx: ExternalContext,
  manifest: DeploymentManifest,
  selection: DeploymentSelection,
  workspaceId: string,
): Promise<DeploymentDispatchItem> {
  const origin = ctx.getSecret("GITLAB_BASE_URL") || "https://gitlab.com";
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

async function githubRequest(
  _ctx: ExternalContext,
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

function parseAllowedList(value: string): Set<string> {
  const entries = value
    .split(",")
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean);
  if (entries.length === 0) {
    throw new Error("The deployment provider allow-list is empty.");
  }
  return new Set(entries);
}

function ciTarget(target: DeploymentTarget): string {
  if (target === "pipeline") return "DataPipeline";
  return target.charAt(0).toUpperCase() + target.slice(1);
}

function signManifest(manifest: DeploymentManifest, key: string): string {
  const payload = Buffer.from(JSON.stringify(manifest), "utf8").toString("base64url");
  const signature = createHmac("sha256", key).update(payload).digest("base64url");
  return `${payload}.${signature}`;
}

function publicDeploymentManifest(
  manifest: DeploymentManifest,
): Omit<DeploymentManifest, "operatorId"> {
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

function verifyManifest(token: string, key: string): DeploymentManifest {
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
    parsed.version !== 2 ||
    typeof parsed.operatorId !== "string" ||
    !parsed.operatorId ||
    (parsed.provider !== "github" && parsed.provider !== "gitlab") ||
    !Array.isArray(parsed.selections)
  ) {
    throw new UserThrownError("The deployment confirmation manifest is invalid.");
  }
  return parsed;
}
