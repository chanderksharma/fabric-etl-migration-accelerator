import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import { type FabricCallContext, requiredSecret } from "../context.js";
import { logServerError, responseError } from "../http/errors.js";
import { fabricFetch } from "../http/fabric-fetch.js";
import { fabricRestTimeoutMs } from "../http/fabric-rest.js";
import { isRecord } from "../validation/common.js";
import { parseInputPath } from "../validation/paths.js";
import { parseSourceFamily } from "../validation/source-family.js";
import { parseWorkflowMetadata } from "../validation/workflow-metadata.js";
import {
  jobHandleKey,
  requireAssessmentOperator,
  signJobHandle,
  StartRateLimiter,
  verifyJobHandle,
} from "./assessment-auth.js";

export interface StartResult {
  /**
   * Opaque, caller-bound job handle. Pass it back unchanged to getAssessmentStatus
   * and cancelAssessment; a bare notebook job ID is rejected.
   */
  jobInstanceId: string;
  notebookJobInstanceId: string;
  statusUrl: string;
}

export interface StatusResult {
  status: string;
  startTimeUtc?: string;
  endTimeUtc?: string;
  exitValue?: string;
  failureReason?: unknown;
}

const startRateLimiter = new StartRateLimiter();
const allowedJobId =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isNotebookJobInstanceId(value: string): boolean {
  return allowedJobId.test(value);
}

/** Attempts per notebook job call, including the first request. */
const notebookJobMaxAttempts = 3;
/** Overall budget for starting a run, including retries and `Retry-After` waits. */
const notebookJobStartDeadlineMs = 90_000;
/** Overall budget for reading or cancelling a run. */
const notebookJobStatusDeadlineMs = 60_000;

/**
 * Fabric REST calls for notebook jobs follow the shared client contract's retry,
 * `Retry-After`, timeout and no-redirect rules, bounded by fewer attempts and an
 * overall deadline so they finish well within the function invocation limit. The
 * 202 of `jobs/execute` is a job instance rather than an operation, so it is
 * returned to the caller unpolled.
 */
function fabricJobFetch(url: string, init: RequestInit, deadlineMs: number): Promise<Response> {
  return fabricFetch(
    url,
    { ...init, redirect: "manual" },
    {
      retryPolicy: "fabric-rest",
      timeoutMs: fabricRestTimeoutMs,
      maxAttempts: notebookJobMaxAttempts,
      deadlineMs,
    },
  );
}

function notebookItemUrl(ctx: FabricCallContext): string {
  const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
  const notebookId = requiredSecret(ctx, "FABRIC_NOTEBOOK_ID");
  return `https://api.fabric.microsoft.com/v1/workspaces/${workspaceId}/items/${notebookId}`;
}

export async function startAssessmentNotebook(
  inputPath: string,
  confirmFabricFit: boolean,
  sourceFamilyValue: string,
  businessDomain: string,
  businessOwner: string,
  workflowMetadataJson: string,
  ctx: FabricCallContext,
): Promise<StartResult> {
  const callerId = requireAssessmentOperator(
    ctx.user.id,
    ctx.getSecret("ASSESSMENT_OPERATOR_IDS"),
  );
  const handleKey = jobHandleKey(ctx);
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
  startRateLimiter.consume(callerId);
  const response = await fabricJobFetch(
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
    notebookJobStartDeadlineMs,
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

  return {
    jobInstanceId: signJobHandle(jobInstanceId, callerId, handleKey),
    notebookJobInstanceId: jobInstanceId,
    statusUrl,
  };
}

export async function cancelAssessment(
  jobInstanceId: string,
  ctx: FabricCallContext,
): Promise<{ status: string }> {
  const callerId = requireAssessmentOperator(
    ctx.user.id,
    ctx.getSecret("ASSESSMENT_OPERATOR_IDS"),
  );
  // The parameter carries the caller-bound handle returned by the start functions.
  const notebookJobId = verifyJobHandle(jobInstanceId, callerId, jobHandleKey(ctx));

  const response = await fabricJobFetch(
    `${notebookItemUrl(ctx)}/jobs/instances/${notebookJobId}/cancel`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${ctx.Tokens.Fabric}`,
        "Content-Type": "application/json",
        "x-ms-fabric-skill": "spark-cli",
      },
      body: "{}",
    },
    notebookJobStatusDeadlineMs,
  );
  if (!response.ok) {
    throw await responseError("Fabric could not cancel the notebook run", response);
  }
  return { status: "Cancelling" };
}

export async function getAssessmentStatus(
  jobInstanceId: string,
  ctx: FabricCallContext,
): Promise<StatusResult> {
  // Only the caller who started the run can read it, so no operator allowlist is needed.
  const notebookJobId = verifyJobHandle(jobInstanceId, ctx.user.id, jobHandleKey(ctx));

  const response = await fabricJobFetch(
    `${notebookItemUrl(ctx)}/jobs/instances/${notebookJobId}`,
    {
      headers: {
        Authorization: `Bearer ${ctx.Tokens.Fabric}`,
        "x-ms-fabric-skill": "spark-cli",
      },
    },
    notebookJobStatusDeadlineMs,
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
    failureReason: sanitizeFailureReason(result.failureReason),
  };
}

export function sanitizeFailureReason(reason: unknown): unknown {
  if (reason === undefined || reason === null || reason === "") {
    return reason;
  }
  const correlationId = logServerError("Fabric reported a notebook run failure", reason);
  const errorCode =
    isRecord(reason) &&
    typeof reason.errorCode === "string" &&
    /^[A-Za-z0-9_.-]{1,100}$/.test(reason.errorCode)
      ? reason.errorCode
      : "NotebookRunFailed";
  return {
    errorCode,
    message: `The notebook run failed. Reference: ${correlationId}`,
  };
}
