import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import type { FabricCallContext } from "../context.js";
import { requireAssessmentOperator } from "../notebook/assessment-auth.js";
import {
  allowedFileName,
  allowedFolder,
  isSafePathSegment,
  parseInputPath,
  parseRelativeFilePath,
} from "../validation/paths.js";
import { parseSourceFamily, validateSourceFamilyFile } from "../validation/source-family.js";
import {
  ensureDirectory,
  ensureParentDirectories,
  type IntakeResult,
  listOneLakeFiles,
  oneLakeBaseUrl,
  oneLakeHeaders,
  uploadFile,
  type UploadResult,
} from "./onelake.js";
import { decodeUploadContent, validateFileSignature } from "./upload-content.js";

/** Stage one browser-uploaded workflow file under `Files/app-intake/<inputFolder>`. */
export async function uploadWorkflow(
  fileName: string,
  contentBase64: string,
  inputFolder: string,
  relativePath: string,
  sourceFamily: string,
  ctx: FabricCallContext,
): Promise<UploadResult> {
  requireAssessmentOperator(ctx.user.id, ctx.getSecret("ASSESSMENT_OPERATOR_IDS"));
  if (!isSafePathSegment(fileName) || !allowedFileName.test(fileName)) {
    throw new UserThrownError("Use a supported workflow file name without path segments.");
  }
  if (!allowedFolder.test(inputFolder)) {
    throw new UserThrownError("The intake folder name is invalid.");
  }
  const selectedSourceFamily = parseSourceFamily(sourceFamily);
  const safeRelativePath = parseRelativeFilePath(relativePath || fileName);
  if (safeRelativePath.split("/").at(-1) !== fileName) {
    throw new UserThrownError("The relative upload path must end with the file name.");
  }
  validateSourceFamilyFile(fileName, selectedSourceFamily);

  const bytes = decodeUploadContent(contentBase64);
  validateFileSignature(fileName, bytes);

  const baseUrl = oneLakeBaseUrl(ctx);
  const inputPath = `app-intake/${inputFolder}`;
  const filePath = `Files/${inputPath}/${safeRelativePath}`;
  const headers = oneLakeHeaders(ctx.Tokens.Storage);

  await ensureDirectory(baseUrl, "Files/app-intake", headers);
  await ensureDirectory(baseUrl, `Files/${inputPath}`, headers);
  await ensureParentDirectories(baseUrl, `Files/${inputPath}`, safeRelativePath, headers);
  await uploadFile(baseUrl, filePath, bytes, headers);

  return { fileName: safeRelativePath, inputPath, size: bytes.length };
}

/** List the supported workflow files already staged in a Lakehouse folder. */
export async function inspectOneLakeFolder(
  inputPath: string,
  sourceFamily: string,
  ctx: FabricCallContext,
): Promise<IntakeResult> {
  const safeInputPath = parseInputPath(inputPath);
  const selectedSourceFamily = parseSourceFamily(sourceFamily);
  const baseUrl = oneLakeBaseUrl(ctx);
  const files = await listOneLakeFiles(
    baseUrl,
    safeInputPath,
    selectedSourceFamily,
    oneLakeHeaders(ctx.Tokens.Storage),
  );
  return { files, inputPath: safeInputPath };
}
