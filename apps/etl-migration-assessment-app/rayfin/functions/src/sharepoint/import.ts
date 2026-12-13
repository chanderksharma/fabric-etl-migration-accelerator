import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import { graphAudience, type GraphCallContext } from "../context.js";
import {
  ensureDirectory,
  ensureParentDirectories,
  type IntakeResult,
  oneLakeBaseUrl,
  oneLakeHeaders,
  uploadFile,
  type UploadResult,
} from "../intake/onelake.js";
import {
  maxBatchBytes,
  maxBatchFiles,
  maxUploadBytes,
  validateFileSignature,
} from "../intake/upload-content.js";
import { requireAssessmentOperator } from "../notebook/assessment-auth.js";
import { isRecord } from "../validation/common.js";
import { allowedFolder } from "../validation/paths.js";
import {
  parseSourceFamily,
  type SourceFamily,
  sourceFamilyForFile,
  validateSourceFamilyFile,
} from "../validation/source-family.js";
import {
  downloadGraphContent,
  graphJson,
  graphText,
  parseGraphRelativePath,
  remoteGraphItem,
  resolveSharePointFolder,
  validateSharePointUrl,
} from "./graph.js";

/** Copy the supported workflow files of a SharePoint folder tree into the Lakehouse. */
export async function importSharePointFolder(
  folderUrl: string,
  inputFolder: string,
  sourceFamily: string,
  ctx: GraphCallContext,
): Promise<IntakeResult> {
  requireAssessmentOperator(ctx.user.id, ctx.getSecret("ASSESSMENT_OPERATOR_IDS"));
  if (!allowedFolder.test(inputFolder)) {
    throw new UserThrownError("The intake folder name is invalid.");
  }
  const selectedSourceFamily = parseSourceFamily(sourceFamily);
  const normalizedUrl = validateSharePointUrl(folderUrl);
  const baseUrl = oneLakeBaseUrl(ctx);
  const inputPath = `app-intake/${inputFolder}`;
  const storageHeaders = oneLakeHeaders(ctx.Tokens.Storage);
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
        const bytes = await downloadGraphContent(
          `https://graph.microsoft.com/v1.0/drives/${encodeURIComponent(driveId)}` +
            `/items/${encodeURIComponent(itemId)}/content`,
          graphHeaders,
          relativePath,
        );
        if (bytes.length !== declaredSize || bytes.length > maxUploadBytes) {
          throw new UserThrownError(
            `${relativePath} changed size or exceeded the 10 MiB limit during download.`,
          );
        }
        validateFileSignature(name, bytes);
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
