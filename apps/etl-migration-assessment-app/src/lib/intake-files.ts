export type IntakeMode = "files" | "folder" | "sharepoint" | "onelake";
export type SourceFamily = "alteryx" | "informatica" | "databricks";

export interface UploadedFile {
  fileName: string;
  size: number;
}

export interface WorkflowMetadataInput {
  workflowPath: string;
  businessDomain: string;
  businessOwner: string;
}

export const maxBatchFiles = 100;
export const maxBatchBytes = 100 * 1024 * 1024;
export const maxFileBytes = 10 * 1024 * 1024;

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunkSize = 32_768;
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return btoa(binary);
}

export function bytesToHex(buffer: ArrayBuffer): string {
  return [...new Uint8Array(buffer)]
    .map((value) => value.toString(16).padStart(2, "0"))
    .join("");
}

export function fileFamily(fileName: string): SourceFamily | null {
  const extension = fileName.toLowerCase().split(".").at(-1);
  if (["yxmd", "yxmc", "yxwz", "yxzp"].includes(extension ?? "")) return "alteryx";
  if (["xml", "json", "zip"].includes(extension ?? "")) return "informatica";
  if (extension === "xlsx") return "databricks";
  return null;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

export function newIntakeBatchFolder(): string {
  return `run-${Date.now().toString(36)}-${crypto.randomUUID().slice(0, 8)}`;
}

/** Returns the first batch-level validation failure for a browser upload, or an empty string. */
export function validateUploadBatch(
  files: ReadonlyArray<Pick<File, "name" | "size">>,
  sourceFamily: SourceFamily | "",
): string {
  if (!sourceFamily) {
    return "Choose a source family before staging files.";
  }
  if (files.length > maxBatchFiles) {
    return "Select no more than 100 files per assessment batch.";
  }
  const totalBytes = files.reduce((total, file) => total + file.size, 0);
  if (totalBytes > maxBatchBytes) {
    return "The assessment batch exceeds the 100 MiB staging limit.";
  }
  const families = new Set(
    files.map((file) => fileFamily(file.name)).filter((family) => family !== null),
  );
  if (families.size !== 1 || !families.has(sourceFamily)) {
    return `Every selected file must match the ${sourceFamily} source family.`;
  }
  return "";
}

export function metadataForStagedFiles(files: UploadedFile[]): WorkflowMetadataInput[] {
  return files.map((file) => ({
    workflowPath: file.fileName,
    businessDomain: "",
    businessOwner: "",
  }));
}

/** Keeps only overrides that name a workflow and set at least one business attribute. */
export function workflowMetadataOverrides(entries: WorkflowMetadataInput[]): WorkflowMetadataInput[] {
  return entries.filter(
    (item) =>
      item.workflowPath.trim() &&
      (item.businessDomain.trim() || item.businessOwner.trim()),
  );
}
