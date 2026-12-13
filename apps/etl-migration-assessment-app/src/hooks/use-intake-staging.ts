import { useState } from "react";

import type { StartAssessmentRequest } from "@/hooks/use-assessment-job";
import {
  bytesToBase64,
  bytesToHex,
  maxFileBytes,
  metadataForStagedFiles,
  newIntakeBatchFolder,
  validateUploadBatch,
  workflowMetadataOverrides,
  type IntakeMode,
  type SourceFamily,
  type UploadedFile,
  type WorkflowMetadataInput,
} from "@/lib/intake-files";
import { errorMessage } from "@/lib/job-status";
import { getRayfinClient } from "@/lib/rayfin-client";

/**
 * Owns intake selection and OneLake staging (browser upload, SharePoint import, OneLake inspection)
 * plus the reviewed scope metadata. Changing any intake input discards the staged scope and job.
 */
export function useIntakeStaging({
  setError,
  onScopeCleared,
}: {
  setError: (message: string) => void;
  onScopeCleared: () => void;
}) {
  const [intakeMode, setIntakeMode] = useState<IntakeMode>("files");
  const [sourceFamily, setSourceFamily] = useState<SourceFamily | "">("");
  const [files, setFiles] = useState<File[]>([]);
  const [uploadedFiles, setUploadedFiles] = useState<UploadedFile[]>([]);
  const [sharePointUrl, setSharePointUrlState] = useState("");
  const [oneLakePath, setOneLakePathState] = useState("");
  const [inputPath, setInputPath] = useState("");
  const [duplicateFiles, setDuplicateFiles] = useState<string[]>([]);
  const [scopeConfirmed, setScopeConfirmed] = useState(false);
  const [businessDomain, setBusinessDomain] = useState("");
  const [businessOwner, setBusinessOwner] = useState("");
  const [workflowMetadata, setWorkflowMetadata] = useState<WorkflowMetadataInput[]>([]);
  const [isUploading, setIsUploading] = useState(false);

  const clearStagedScope = () => {
    setUploadedFiles([]);
    setDuplicateFiles([]);
    setInputPath("");
    setScopeConfirmed(false);
    setWorkflowMetadata([]);
    setBusinessDomain("");
    setBusinessOwner("");
    onScopeCleared();
    setError("");
  };

  const applyStagedScope = (stagedFiles: UploadedFile[], stagedPath: string) => {
    setUploadedFiles(stagedFiles);
    setInputPath(stagedPath);
    setWorkflowMetadata(metadataForStagedFiles(stagedFiles));
  };

  const runStaging = async (stage: () => Promise<void>) => {
    setError("");
    setIsUploading(true);
    clearStagedScope();
    try {
      await stage();
    } catch (reason) {
      setError(errorMessage(reason));
    } finally {
      setIsUploading(false);
    }
  };

  const upload = () => {
    const batchFolder = newIntakeBatchFolder();
    return runStaging(async () => {
      const validationError = validateUploadBatch(files, sourceFamily);
      if (validationError || !sourceFamily) throw new Error(validationError);
      const results: UploadedFile[] = [];
      const seenHashes = new Set<string>();
      const duplicates: string[] = [];
      let stagedPath = "";
      for (const file of files) {
        if (file.size > maxFileBytes) {
          throw new Error(`${file.name} exceeds the 10 MiB upload limit.`);
        }
        const content = await file.arrayBuffer();
        const digest = bytesToHex(await crypto.subtle.digest("SHA-256", content));
        if (seenHashes.has(digest)) {
          duplicates.push(file.name);
          continue;
        }
        seenHashes.add(digest);
        const result = await getRayfinClient().functions.uploadWorkflow.invoke(
          {
            fileName: file.name,
            contentBase64: bytesToBase64(new Uint8Array(content)),
            inputFolder: batchFolder,
            relativePath:
              (file as File & { webkitRelativePath?: string }).webkitRelativePath ||
              file.name,
            sourceFamily,
          },
          { timeoutMs: 250_000 },
        );
        stagedPath = result.inputPath;
        results.push({ fileName: result.fileName, size: result.size });
      }
      applyStagedScope(results, stagedPath);
      setDuplicateFiles(duplicates);
    });
  };

  const importSharePoint = () => {
    const batchFolder = newIntakeBatchFolder();
    return runStaging(async () => {
      if (!sourceFamily) throw new Error("Choose a source family.");
      if (!sharePointUrl.trim()) throw new Error("Enter a SharePoint folder URL.");
      const result = await getRayfinClient().functions.importSharePointFolder.invoke(
        { folderUrl: sharePointUrl.trim(), inputFolder: batchFolder, sourceFamily },
        { timeoutMs: 250_000 },
      );
      applyStagedScope(result.files, result.inputPath);
    });
  };

  const inspectOneLake = () =>
    runStaging(async () => {
      if (!sourceFamily) throw new Error("Choose a source family.");
      if (!oneLakePath.trim()) throw new Error("Enter a Lakehouse Files path.");
      const result = await getRayfinClient().functions.inspectOneLakeFolder.invoke(
        { inputPath: oneLakePath.trim(), sourceFamily },
        { timeoutMs: 120_000 },
      );
      applyStagedScope(result.files, result.inputPath);
    });

  const selectSourceFamily = (value: SourceFamily | "") => {
    setSourceFamily(value);
    setFiles([]);
    clearStagedScope();
  };

  const selectIntakeMode = (mode: IntakeMode) => {
    setIntakeMode(mode);
    setFiles([]);
    clearStagedScope();
  };

  const selectFiles = (selected: File[]) => {
    setFiles(selected);
    clearStagedScope();
  };

  const setSharePointUrl = (value: string) => {
    setSharePointUrlState(value);
    clearStagedScope();
  };

  const setOneLakePath = (value: string) => {
    setOneLakePathState(value);
    clearStagedScope();
  };

  const addWorkflowMetadata = () =>
    setWorkflowMetadata((current) => [
      ...current,
      { workflowPath: "", businessDomain: "", businessOwner: "" },
    ]);

  const updateWorkflowMetadata = (index: number, patch: Partial<WorkflowMetadataInput>) =>
    setWorkflowMetadata((current) =>
      current.map((entry, entryIndex) => (entryIndex === index ? { ...entry, ...patch } : entry)),
    );

  const startRequest = (): StartAssessmentRequest => ({
    inputPath,
    sourceFamily,
    businessDomain,
    businessOwner,
    workflowMetadataJson: JSON.stringify(workflowMetadataOverrides(workflowMetadata)),
  });

  return {
    intakeMode,
    sourceFamily,
    files,
    uploadedFiles,
    sharePointUrl,
    oneLakePath,
    inputPath,
    duplicateFiles,
    scopeConfirmed,
    businessDomain,
    businessOwner,
    workflowMetadata,
    isUploading,
    selectSourceFamily,
    selectIntakeMode,
    selectFiles,
    setSharePointUrl,
    setOneLakePath,
    setScopeConfirmed,
    setBusinessDomain,
    setBusinessOwner,
    addWorkflowMetadata,
    updateWorkflowMetadata,
    upload,
    importSharePoint,
    inspectOneLake,
    startRequest,
  };
}
