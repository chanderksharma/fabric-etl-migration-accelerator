import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import { requiredSecret, type SecretSource } from "../context.js";
import { logServerError, responseError } from "../http/errors.js";
import { fabricFetch } from "../http/fabric-fetch.js";
import { isRecord } from "../validation/common.js";
import { encodePath } from "../validation/paths.js";
import {
  type SourceFamily,
  sourceFamilyForFile,
  validateSourceFamilyFile,
} from "../validation/source-family.js";

export interface UploadResult {
  fileName: string;
  inputPath: string;
  size: number;
}

export interface IntakeResult {
  files: UploadResult[];
  inputPath: string;
}

/** The OneLake DFS root of the configured assessment Lakehouse. */
export function oneLakeBaseUrl(ctx: SecretSource): string {
  const workspaceId = requiredSecret(ctx, "FABRIC_WORKSPACE_ID");
  const lakehouseId = requiredSecret(ctx, "FABRIC_LAKEHOUSE_ID");
  return `https://onelake.dfs.fabric.microsoft.com/${workspaceId}/${lakehouseId}`;
}

export function oneLakeHeaders(storageToken: string): Record<string, string> {
  return {
    Authorization: `Bearer ${storageToken}`,
    "x-ms-version": "2023-11-03",
  };
}

export async function ensureParentDirectories(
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

export async function ensureDirectory(
  baseUrl: string,
  directoryPath: string,
  headers: Record<string, string>,
): Promise<void> {
  const response = await fabricFetch(`${baseUrl}/${encodePath(directoryPath)}?resource=directory`, {
    method: "PUT",
    headers,
  });
  if (!response.ok && response.status !== 409) {
    throw await responseError("OneLake could not create the intake directory", response);
  }
}

export async function uploadFile(
  baseUrl: string,
  filePath: string,
  bytes: Buffer,
  headers: Record<string, string>,
): Promise<void> {
  const url = `${baseUrl}/${encodePath(filePath)}`;
  const uploadBody = new Uint8Array(bytes.length);
  uploadBody.set(bytes);
  const create = await fabricFetch(`${url}?resource=file`, {
    method: "PUT",
    headers: { ...headers, "If-None-Match": "*" },
  });
  if (!create.ok) {
    throw await responseError("OneLake could not create the workflow file", create);
  }

  try {
    const append = await fabricFetch(`${url}?action=append&position=0`, {
      method: "PATCH",
      headers: { ...headers, "Content-Type": "application/octet-stream" },
      body: uploadBody.buffer,
    });
    if (!append.ok) {
      throw await responseError("OneLake could not upload the workflow file", append);
    }

    const flush = await fabricFetch(`${url}?action=flush&position=${bytes.length}`, {
      method: "PATCH",
      headers,
    });
    if (!flush.ok) {
      throw await responseError("OneLake could not finalize the workflow file", flush);
    }
  } catch (reason) {
    // Remove the partial file so a retry is not blocked by If-None-Match: *.
    await deletePartialFile(url, headers);
    throw reason;
  }
}

async function deletePartialFile(url: string, headers: Record<string, string>): Promise<void> {
  try {
    const response = await fabricFetch(url, { method: "DELETE", headers });
    if (!response.ok && response.status !== 404) {
      logServerError(
        "OneLake could not delete a partial workflow file",
        `HTTP ${response.status}`,
      );
    }
  } catch (reason) {
    logServerError("OneLake could not delete a partial workflow file", reason);
  }
}

export async function listOneLakeFiles(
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
  const response = await fabricFetch(`${baseUrl}?${query.toString()}`, { headers });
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
