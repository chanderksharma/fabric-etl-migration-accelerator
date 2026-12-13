import { CloudDownload, FileUp, FolderOpen, LoaderCircle } from "lucide-react";

import type { IntakeMode } from "@/lib/intake-files";

const primaryButtonClass =
  "mt-4 inline-flex items-center gap-2 rounded-lg bg-brand px-4 py-2 text-300 font-semibold text-on-brand disabled:cursor-not-allowed disabled:opacity-50";

export function IntakeMethodInputs({
  intakeMode,
  hasSourceFamily,
  fileCount,
  sharePointUrl,
  oneLakePath,
  isUploading,
  onFilesSelected,
  onUpload,
  onSharePointUrlChange,
  onImportSharePoint,
  onOneLakePathChange,
  onInspectOneLake,
}: {
  intakeMode: IntakeMode;
  hasSourceFamily: boolean;
  fileCount: number;
  sharePointUrl: string;
  oneLakePath: string;
  isUploading: boolean;
  onFilesSelected: (files: File[]) => void;
  onUpload: () => void;
  onSharePointUrlChange: (value: string) => void;
  onImportSharePoint: () => void;
  onOneLakePathChange: (value: string) => void;
  onInspectOneLake: () => void;
}) {
  if (intakeMode === "sharepoint") {
    return (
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
          onChange={(event) => onSharePointUrlChange(event.target.value)}
        />
        <button
          type="button"
          className={primaryButtonClass}
          disabled={!hasSourceFamily || !sharePointUrl.trim() || isUploading}
          onClick={onImportSharePoint}
        >
          {isUploading ? <LoaderCircle className="icon-size-200 animate-spin" /> : <CloudDownload className="icon-size-200" />}
          Import SharePoint folder
        </button>
        <p className="mt-2 text-100 text-muted-foreground">
          Uses the Fabric App identity. The identity requires Microsoft Graph application permission and a site-specific SharePoint grant.
        </p>
      </div>
    );
  }

  if (intakeMode === "onelake") {
    return (
      <div className="mt-4">
        <label className="text-200 font-semibold" htmlFor="onelake-folder-path">
          Lakehouse Files path
        </label>
        <input
          id="onelake-folder-path"
          className="mt-2 w-full rounded-lg border bg-background px-3 py-2 text-200"
          placeholder="etl-assessment/input"
          value={oneLakePath}
          onChange={(event) => onOneLakePathChange(event.target.value)}
        />
        <button
          type="button"
          className={primaryButtonClass}
          disabled={!hasSourceFamily || !oneLakePath.trim() || isUploading}
          onClick={onInspectOneLake}
        >
          {isUploading ? <LoaderCircle className="icon-size-200 animate-spin" /> : <FolderOpen className="icon-size-200" />}
          Inspect OneLake folder
        </button>
      </div>
    );
  }

  const isFolder = intakeMode === "folder";
  return (
    <>
      <input
        className="mt-4 block w-full rounded-lg border bg-background p-3 text-300 focus:outline-none focus:ring-2 focus:ring-ring"
        type="file"
        multiple
        accept=".yxmd,.yxmc,.yxwz,.yxzp,.xml,.json,.zip,.xlsx"
        ref={(element) => {
          if (!element) return;
          if (isFolder) {
            element.setAttribute("webkitdirectory", "");
          } else {
            element.removeAttribute("webkitdirectory");
          }
        }}
        onChange={(event) => onFilesSelected(Array.from(event.target.files ?? []))}
      />
      <div className="mt-4 flex flex-wrap items-center gap-3">
        <button
          className="inline-flex items-center gap-2 rounded-lg bg-brand px-4 py-2 text-300 font-semibold text-on-brand focus:outline-none focus:ring-2 focus:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
          type="button"
          disabled={!hasSourceFamily || fileCount === 0 || isUploading}
          onClick={onUpload}
        >
          {isUploading ? <LoaderCircle className="icon-size-200 animate-spin" /> : isFolder ? <FolderOpen className="icon-size-200" /> : <FileUp className="icon-size-200" />}
          Stage {isFolder ? "folder" : "files"}
        </button>
        <span className="text-200 text-muted-foreground">
          {fileCount ? `${fileCount} file${fileCount === 1 ? "" : "s"} selected` : "No files selected"}
        </span>
      </div>
    </>
  );
}
