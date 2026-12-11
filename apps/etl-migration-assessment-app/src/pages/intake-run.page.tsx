import { useEffect, useState } from "react";
import {
  CheckCircle2,
  CloudDownload,
  FileUp,
  FolderOpen,
  LoaderCircle,
  Play,
  Plus,
  RefreshCw,
  XCircle,
} from "lucide-react";

import { useAssessmentRunContext } from "@/hooks/assessment-run.context";
import { formatFailureReason } from "@/lib/format-value";
import { getRayfinClient } from "@/lib/rayfin-client";
import { PageFrame } from "@/pages/portfolio.page";

interface UploadedFile {
  fileName: string;
  size: number;
}

interface WorkflowMetadataInput {
  workflowPath: string;
  businessDomain: string;
  businessOwner: string;
}

type IntakeMode = "files" | "folder" | "sharepoint" | "onelake";
type SourceFamily = "alteryx" | "informatica" | "databricks";

const terminalStatuses = new Set(["Completed", "Failed", "Cancelled", "Deduped"]);

export function IntakeRunPage({
  onOpenPortfolio,
}: {
  onOpenPortfolio?: () => void;
} = {}) {
  const { refreshRuns } = useAssessmentRunContext();
  const [intakeMode, setIntakeMode] = useState<IntakeMode>("files");
  const [sourceFamily, setSourceFamily] = useState<SourceFamily | "">("");
  const [files, setFiles] = useState<File[]>([]);
  const [uploadedFiles, setUploadedFiles] = useState<UploadedFile[]>([]);
  const [sharePointUrl, setSharePointUrl] = useState("");
  const [oneLakePath, setOneLakePath] = useState("");
  const [inputPath, setInputPath] = useState("");
  const [jobInstanceId, setJobInstanceId] = useState("");
  const [jobStatus, setJobStatus] = useState("");
  const [error, setError] = useState("");
  const [duplicateFiles, setDuplicateFiles] = useState<string[]>([]);
  const [scopeConfirmed, setScopeConfirmed] = useState(false);
  const [businessDomain, setBusinessDomain] = useState("");
  const [businessOwner, setBusinessOwner] = useState("");
  const [workflowMetadata, setWorkflowMetadata] = useState<WorkflowMetadataInput[]>([]);
  const [isUploading, setIsUploading] = useState(false);
  const [isStarting, setIsStarting] = useState(false);
  const [isCancelling, setIsCancelling] = useState(false);

  const clearStagedScope = () => {
    setUploadedFiles([]);
    setDuplicateFiles([]);
    setInputPath("");
    setScopeConfirmed(false);
    setWorkflowMetadata([]);
    setBusinessDomain("");
    setBusinessOwner("");
    setJobInstanceId("");
    setJobStatus("");
    setError("");
  };

  const applyStagedScope = (stagedFiles: UploadedFile[], stagedPath: string) => {
    setUploadedFiles(stagedFiles);
    setInputPath(stagedPath);
    setWorkflowMetadata(
      stagedFiles.map((file) => ({
        workflowPath: file.fileName,
        businessDomain: "",
        businessOwner: "",
      })),
    );
  };

  useEffect(() => {
    if (!jobInstanceId || terminalStatuses.has(jobStatus)) {
      return;
    }

    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    let consecutiveErrors = 0;
    const poll = async () => {
      try {
        const status = await getRayfinClient().functions.getAssessmentStatus.invoke(
          { jobInstanceId },
          { timeoutMs: 120_000 },
        );
        if (cancelled) return;
        consecutiveErrors = 0;
        setJobStatus(status.status);
        if (status.status === "Completed") {
          await refreshRuns({ selectLatest: true });
        } else if (status.status === "Failed" || status.status === "Cancelled") {
          const reason = formatFailureReason(status.failureReason);
          if (reason) setError(reason);
        }
        if (!terminalStatuses.has(status.status)) {
          timer = setTimeout(poll, 5_000);
        }
      } catch (reason) {
        if (cancelled) return;
        consecutiveErrors += 1;
        if (consecutiveErrors < 3) {
          timer = setTimeout(poll, 5_000);
        } else {
          setError(reason instanceof Error ? reason.message : String(reason));
        }
      }
    };
    timer = setTimeout(poll, 3_000);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [jobInstanceId, jobStatus, refreshRuns]);

  const upload = async () => {
    setError("");
    setIsUploading(true);
    clearStagedScope();
    const batchFolder = `run-${Date.now().toString(36)}-${crypto.randomUUID().slice(0, 8)}`;
    try {
      if (!sourceFamily) {
        throw new Error("Choose a source family before staging files.");
      }
      if (files.length > 100) {
        throw new Error("Select no more than 100 files per assessment batch.");
      }
      const totalBytes = files.reduce((total, file) => total + file.size, 0);
      if (totalBytes > 100 * 1024 * 1024) {
        throw new Error("The assessment batch exceeds the 100 MiB staging limit.");
      }
      const families = new Set(
        files.map(fileFamily).filter((family): family is string => family !== null),
      );
      if (families.size !== 1 || !families.has(sourceFamily)) {
        throw new Error(`Every selected file must match the ${sourceFamily} source family.`);
      }

      const results: UploadedFile[] = [];
      const seenHashes = new Set<string>();
      const duplicates: string[] = [];
      let stagedPath = "";
      for (const file of files) {
        if (file.size > 10 * 1024 * 1024) {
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
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setIsUploading(false);
    }
  };

  const importSharePoint = async () => {
    setError("");
    setIsUploading(true);
    clearStagedScope();
    const batchFolder = `run-${Date.now().toString(36)}-${crypto.randomUUID().slice(0, 8)}`;
    try {
      if (!sourceFamily) throw new Error("Choose a source family.");
      if (!sharePointUrl.trim()) throw new Error("Enter a SharePoint folder URL.");
      const result = await getRayfinClient().functions.importSharePointFolder.invoke(
        {
          folderUrl: sharePointUrl.trim(),
          inputFolder: batchFolder,
          sourceFamily,
        },
        { timeoutMs: 250_000 },
      );
      applyStagedScope(result.files, result.inputPath);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setIsUploading(false);
    }
  };

  const inspectOneLake = async () => {
    setError("");
    setIsUploading(true);
    clearStagedScope();
    try {
      if (!sourceFamily) throw new Error("Choose a source family.");
      if (!oneLakePath.trim()) throw new Error("Enter a Lakehouse Files path.");
      const result = await getRayfinClient().functions.inspectOneLakeFolder.invoke(
        { inputPath: oneLakePath.trim(), sourceFamily },
        { timeoutMs: 120_000 },
      );
      applyStagedScope(result.files, result.inputPath);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setIsUploading(false);
    }
  };

  const cancel = async () => {
    if (!jobInstanceId) return;
    setError("");
    setIsCancelling(true);
    try {
      const result = await getRayfinClient().functions.cancelAssessment.invoke(
        { jobInstanceId },
        { timeoutMs: 120_000 },
      );
      setJobStatus(result.status);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setIsCancelling(false);
    }
  };

  const start = async () => {
    setError("");
    setIsStarting(true);
    try {
      const result = await getRayfinClient().functions.startAssessment.invoke(
        {
          inputPath,
          sourceFamily,
          businessDomain,
          businessOwner,
          workflowMetadataJson: JSON.stringify(
            workflowMetadata.filter(
              (item) =>
                item.workflowPath.trim() &&
                (item.businessDomain.trim() || item.businessOwner.trim()),
            ),
          ),
        },
        { timeoutMs: 120_000 },
      );
      setJobInstanceId(result.jobInstanceId);
      setJobStatus("Submitted");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setIsStarting(false);
    }
  };

  return (
    <PageFrame
      title="Intake and run"
      subtitle="Stage approved workflow exports in OneLake and start the governed assessment notebook."
    >
      <div className="grid gap-(--grid-gap) xl:grid-cols-5">
        <section className="rounded-xl border bg-card p-6 shadow-container-2 xl:col-span-3">
          <div className="flex items-start gap-3">
            <FileUp className="icon-size-400 text-brand-foreground" aria-hidden="true" />
            <div>
              <h2 className="font-visual-title text-visual-title font-semibold">Select and stage workflow exports</h2>
              <p className="mt-1 text-300 text-muted-foreground">
                Supported files: Alteryx (YXMD, YXMC, YXWZ, YXZP), PowerCenter XML,
                IDMC JSON/ZIP, and Databricks XLSX inventory. Maximum 10 MiB per file.
              </p>
            </div>
          </div>
          <div className="mt-6">
            <label className="text-200 font-semibold" htmlFor="intake-source-family">
              Source family
            </label>
            <select
              id="intake-source-family"
              className="mt-2 w-full rounded-lg border bg-background px-3 py-2 text-200"
              value={sourceFamily}
              onChange={(event) => {
                setSourceFamily(event.target.value as SourceFamily | "");
                setFiles([]);
                clearStagedScope();
              }}
            >
              <option value="">Choose a source family</option>
              <option value="alteryx">Alteryx</option>
              <option value="informatica">Informatica PowerCenter or IDMC</option>
              <option value="databricks">Databricks</option>
            </select>
          </div>
          <div className="mt-4 grid gap-2 sm:grid-cols-2" aria-label="Intake method">
            {([
              ["files", "Files"],
              ["folder", "Browser folder"],
              ["sharepoint", "SharePoint folder"],
              ["onelake", "OneLake folder"],
            ] as const).map(([mode, label]) => (
              <button
                key={mode}
                type="button"
                aria-pressed={intakeMode === mode}
                className={`rounded-lg border px-3 py-2 text-left text-200 font-semibold ${
                  intakeMode === mode ? "border-brand bg-muted" : "hover:bg-hover"
                }`}
                onClick={() => {
                  setIntakeMode(mode);
                  setFiles([]);
                  clearStagedScope();
                }}
              >
                {label}
              </button>
            ))}
          </div>
          {(intakeMode === "files" || intakeMode === "folder") && (
            <>
              <input
                className="mt-4 block w-full rounded-lg border bg-background p-3 text-300 focus:outline-none focus:ring-2 focus:ring-ring"
                type="file"
                multiple
                accept=".yxmd,.yxmc,.yxwz,.yxzp,.xml,.json,.zip,.xlsx"
                ref={(element) => {
                  if (!element) return;
                  if (intakeMode === "folder") {
                    element.setAttribute("webkitdirectory", "");
                  } else {
                    element.removeAttribute("webkitdirectory");
                  }
                }}
                onChange={(event) => {
                  setFiles(Array.from(event.target.files ?? []));
                  clearStagedScope();
                }}
              />
              <div className="mt-4 flex flex-wrap items-center gap-3">
                <button
                  className="inline-flex items-center gap-2 rounded-lg bg-brand px-4 py-2 text-300 font-semibold text-on-brand focus:outline-none focus:ring-2 focus:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
                  type="button"
                  disabled={!sourceFamily || files.length === 0 || isUploading}
                  onClick={() => void upload()}
                >
                  {isUploading ? <LoaderCircle className="icon-size-200 animate-spin" /> : intakeMode === "folder" ? <FolderOpen className="icon-size-200" /> : <FileUp className="icon-size-200" />}
                  Stage {intakeMode === "folder" ? "folder" : "files"}
                </button>
                <span className="text-200 text-muted-foreground">
                  {files.length ? `${files.length} file${files.length === 1 ? "" : "s"} selected` : "No files selected"}
                </span>
              </div>
            </>
          )}
          {intakeMode === "sharepoint" && (
            <div className="mt-4">
              <label className="text-200 font-semibold" htmlFor="sharepoint-folder-url">
                SharePoint folder URL
              </label>
              <input
                id="sharepoint-folder-url"
                type="url"
                className="mt-2 w-full rounded-lg border bg-background px-3 py-2 text-200"
                placeholder="https://contoso.sharepoint.com/sites/migrations/Shared%20Documents/exports"
                value={sharePointUrl}
                onChange={(event) => {
                  setSharePointUrl(event.target.value);
                  clearStagedScope();
                }}
              />
              <button
                type="button"
                className="mt-4 inline-flex items-center gap-2 rounded-lg bg-brand px-4 py-2 text-300 font-semibold text-on-brand disabled:cursor-not-allowed disabled:opacity-50"
                disabled={!sourceFamily || !sharePointUrl.trim() || isUploading}
                onClick={() => void importSharePoint()}
              >
                {isUploading ? <LoaderCircle className="icon-size-200 animate-spin" /> : <CloudDownload className="icon-size-200" />}
                Import SharePoint folder
              </button>
              <p className="mt-2 text-100 text-muted-foreground">
                Uses the Fabric App identity. The identity requires Microsoft Graph application permission and a site-specific SharePoint grant.
              </p>
            </div>
          )}
          {intakeMode === "onelake" && (
            <div className="mt-4">
              <label className="text-200 font-semibold" htmlFor="onelake-folder-path">
                Lakehouse Files path
              </label>
              <input
                id="onelake-folder-path"
                className="mt-2 w-full rounded-lg border bg-background px-3 py-2 text-200"
                placeholder="etl-assessment/input"
                value={oneLakePath}
                onChange={(event) => {
                  setOneLakePath(event.target.value);
                  clearStagedScope();
                }}
              />
              <button
                type="button"
                className="mt-4 inline-flex items-center gap-2 rounded-lg bg-brand px-4 py-2 text-300 font-semibold text-on-brand disabled:cursor-not-allowed disabled:opacity-50"
                disabled={!sourceFamily || !oneLakePath.trim() || isUploading}
                onClick={() => void inspectOneLake()}
              >
                {isUploading ? <LoaderCircle className="icon-size-200 animate-spin" /> : <FolderOpen className="icon-size-200" />}
                Inspect OneLake folder
              </button>
            </div>
          )}
          {uploadedFiles.length > 0 && (
            <>
              <div className="mt-5 rounded-lg border p-4">
                <h3 className="font-semibold">Staged scope preview</h3>
                <p className="mt-1 text-200 text-muted-foreground">
                  {uploadedFiles.length} unique file{uploadedFiles.length === 1 ? "" : "s"} staged
                  {duplicateFiles.length
                    ? `; ${duplicateFiles.length} duplicate${duplicateFiles.length === 1 ? "" : "s"} skipped`
                    : "; no duplicate content detected"}.
                </p>
                <ul className="mt-3 space-y-2" aria-label="Staged files">
                  {uploadedFiles.map((file) => (
                    <li key={file.fileName} className="flex items-center justify-between rounded-lg bg-muted px-3 py-2 text-200">
                      <span>{file.fileName}</span>
                      <span className="text-muted-foreground">{formatBytes(file.size)}</span>
                    </li>
                  ))}
                </ul>
                {duplicateFiles.length > 0 && (
                  <p className="mt-3 text-200 text-muted-foreground">
                    Skipped duplicates: {duplicateFiles.join(", ")}
                  </p>
                )}
              </div>
              <div className="mt-4 grid gap-4 rounded-lg border p-4 md:grid-cols-2">
                <div>
                  <label className="text-200 font-semibold" htmlFor="intake-business-domain">
                    Business domain (optional)
                  </label>
                  <input
                    id="intake-business-domain"
                    className="mt-2 w-full rounded-lg border bg-background px-3 py-2 text-200"
                    maxLength={256}
                    placeholder="Unassigned"
                    value={businessDomain}
                    onChange={(event) => setBusinessDomain(event.target.value)}
                  />
                </div>
                <div>
                  <label className="text-200 font-semibold" htmlFor="intake-business-owner">
                    Owner (optional)
                  </label>
                  <input
                    id="intake-business-owner"
                    className="mt-2 w-full rounded-lg border bg-background px-3 py-2 text-200"
                    maxLength={256}
                    placeholder="Unassigned"
                    value={businessOwner}
                    onChange={(event) => setBusinessOwner(event.target.value)}
                  />
                </div>
                <p className="text-200 text-muted-foreground md:col-span-2">
                  These values apply to every asset discovered in this staged batch.
                </p>
              </div>
              <div className="mt-4 rounded-lg border p-4">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <h3 className="font-semibold">Workflow metadata overrides</h3>
                    <p className="mt-1 text-200 text-muted-foreground">
                      Match a staged path, native workflow ID, or Databricks job name.
                    </p>
                  </div>
                  <button
                    type="button"
                    className="inline-flex items-center gap-2 rounded-lg border px-3 py-2 text-200 font-semibold hover:bg-hover"
                    onClick={() =>
                      setWorkflowMetadata((current) => [
                        ...current,
                        { workflowPath: "", businessDomain: "", businessOwner: "" },
                      ])
                    }
                  >
                    <Plus className="icon-size-200" />
                    Add workflow key
                  </button>
                </div>
                <div className="mt-4 space-y-3">
                  {workflowMetadata.map((item, index) => (
                    <div
                      key={index}
                      className="grid gap-3 rounded-lg bg-muted p-3 md:grid-cols-3"
                    >
                      <div>
                        <label className="text-100 font-semibold" htmlFor={`workflow-key-${index}`}>
                          Workflow key
                        </label>
                        <input
                          id={`workflow-key-${index}`}
                          className="mt-1 w-full rounded-lg border bg-background px-3 py-2 text-200"
                          maxLength={512}
                          value={item.workflowPath}
                          onChange={(event) =>
                            setWorkflowMetadata((current) =>
                              current.map((entry, entryIndex) =>
                                entryIndex === index
                                  ? { ...entry, workflowPath: event.target.value }
                                  : entry,
                              ),
                            )
                          }
                        />
                      </div>
                      <div>
                        <label className="text-100 font-semibold" htmlFor={`workflow-domain-${index}`}>
                          Business domain
                        </label>
                        <input
                          id={`workflow-domain-${index}`}
                          className="mt-1 w-full rounded-lg border bg-background px-3 py-2 text-200"
                          maxLength={256}
                          value={item.businessDomain}
                          onChange={(event) =>
                            setWorkflowMetadata((current) =>
                              current.map((entry, entryIndex) =>
                                entryIndex === index
                                  ? { ...entry, businessDomain: event.target.value }
                                  : entry,
                              ),
                            )
                          }
                        />
                      </div>
                      <div>
                        <label className="text-100 font-semibold" htmlFor={`workflow-owner-${index}`}>
                          Owner
                        </label>
                        <input
                          id={`workflow-owner-${index}`}
                          className="mt-1 w-full rounded-lg border bg-background px-3 py-2 text-200"
                          maxLength={256}
                          value={item.businessOwner}
                          onChange={(event) =>
                            setWorkflowMetadata((current) =>
                              current.map((entry, entryIndex) =>
                                entryIndex === index
                                  ? { ...entry, businessOwner: event.target.value }
                                  : entry,
                              ),
                            )
                          }
                        />
                      </div>
                    </div>
                  ))}
                </div>
              </div>
              <label className="mt-4 flex items-start gap-3 rounded-lg border border-brand p-4 text-200">
                <input
                  className="mt-1"
                  type="checkbox"
                  checked={scopeConfirmed}
                  onChange={(event) => setScopeConfirmed(event.target.checked)}
                />
                <span>
                  I reviewed the staged file scope. The notebook will perform bounded discovery,
                  fingerprint verification, and static assessment without generating code.
                </span>
              </label>
            </>
          )}
        </section>

        <section className="rounded-xl border bg-card p-6 shadow-container-2 xl:col-span-2">
          <h2 className="font-visual-title text-visual-title font-semibold">Assessment run</h2>
          <p className="mt-1 text-300 text-muted-foreground">
            The notebook validates fingerprints, assesses the staged folder, and persists a new latest-completed run.
          </p>
          <button
            className="mt-6 inline-flex w-full items-center justify-center gap-2 rounded-lg bg-brand px-4 py-3 text-300 font-semibold text-on-brand focus:outline-none focus:ring-2 focus:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
            type="button"
            disabled={!inputPath || !scopeConfirmed || isStarting || Boolean(jobInstanceId && !terminalStatuses.has(jobStatus))}
            onClick={() => void start()}
          >
            {isStarting ? <LoaderCircle className="icon-size-200 animate-spin" /> : <Play className="icon-size-200" />}
            Run assessment
          </button>
          {jobInstanceId && !terminalStatuses.has(jobStatus) && (
            <button
              className="mt-3 inline-flex w-full items-center justify-center gap-2 rounded-lg border px-4 py-3 text-300 font-semibold hover:bg-hover disabled:cursor-not-allowed disabled:opacity-50"
              type="button"
              disabled={isCancelling}
              onClick={() => void cancel()}
            >
              {isCancelling ? <LoaderCircle className="icon-size-200 animate-spin" /> : <XCircle className="icon-size-200" />}
              Cancel assessment
            </button>
          )}
          <div className="mt-6 rounded-lg bg-muted p-4">
            <p className="text-200 text-muted-foreground">Status</p>
            <div className="mt-2 flex items-center gap-2 font-semibold">
              {jobStatus === "Completed" ? (
                <CheckCircle2 className="icon-size-200 text-success" />
              ) : jobStatus === "Failed" || jobStatus === "Cancelled" ? (
                <XCircle className="icon-size-200 text-destructive" />
              ) : jobStatus ? (
                <RefreshCw className="icon-size-200 animate-spin text-brand-foreground" />
              ) : null}
              <span>{jobStatus || "Waiting for staged files"}</span>
            </div>
            {jobInstanceId && <p className="mt-2 break-all font-monospace text-100 text-muted-foreground">{jobInstanceId}</p>}
            {jobStatus === "Completed" && onOpenPortfolio && (
              <button
                type="button"
                className="mt-4 inline-flex w-full items-center justify-center rounded-lg border bg-background px-4 py-2 text-200 font-semibold hover:bg-hover"
                onClick={onOpenPortfolio}
              >
                View Portfolio →
              </button>
            )}
          </div>
        </section>
      </div>
      {error && (
        <div role="alert" className="rounded-xl border border-destructive bg-card p-4 text-destructive">
          {error}
        </div>
      )}
    </PageFrame>
  );
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunkSize = 32_768;
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return btoa(binary);
}

function bytesToHex(buffer: ArrayBuffer): string {
  return [...new Uint8Array(buffer)]
    .map((value) => value.toString(16).padStart(2, "0"))
    .join("");
}

function fileFamily(file: File): string | null {
  const extension = file.name.toLowerCase().split(".").at(-1);
  if (["yxmd", "yxmc", "yxwz", "yxzp"].includes(extension ?? "")) return "alteryx";
  if (["xml", "json", "zip"].includes(extension ?? "")) return "informatica";
  if (extension === "xlsx") return "databricks";
  return null;
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}
