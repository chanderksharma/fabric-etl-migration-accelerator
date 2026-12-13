import { WorkflowMetadataOverrides } from "@/components/intake/workflow-metadata-overrides";
import {
  formatBytes,
  type UploadedFile,
  type WorkflowMetadataInput,
} from "@/lib/intake-files";

export function StagedScopeReview({
  uploadedFiles,
  duplicateFiles,
  businessDomain,
  businessOwner,
  workflowMetadata,
  scopeConfirmed,
  onBusinessDomainChange,
  onBusinessOwnerChange,
  onAddWorkflowMetadata,
  onUpdateWorkflowMetadata,
  onScopeConfirmedChange,
}: {
  uploadedFiles: UploadedFile[];
  duplicateFiles: string[];
  businessDomain: string;
  businessOwner: string;
  workflowMetadata: WorkflowMetadataInput[];
  scopeConfirmed: boolean;
  onBusinessDomainChange: (value: string) => void;
  onBusinessOwnerChange: (value: string) => void;
  onAddWorkflowMetadata: () => void;
  onUpdateWorkflowMetadata: (index: number, patch: Partial<WorkflowMetadataInput>) => void;
  onScopeConfirmedChange: (value: boolean) => void;
}) {
  return (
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
            onChange={(event) => onBusinessDomainChange(event.target.value)}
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
            onChange={(event) => onBusinessOwnerChange(event.target.value)}
          />
        </div>
        <p className="text-200 text-muted-foreground md:col-span-2">
          These values apply to every asset discovered in this staged batch.
        </p>
      </div>
      <WorkflowMetadataOverrides
        entries={workflowMetadata}
        onAdd={onAddWorkflowMetadata}
        onUpdate={onUpdateWorkflowMetadata}
      />
      <label className="mt-4 flex items-start gap-3 rounded-lg border border-brand p-4 text-200">
        <input
          className="mt-1"
          type="checkbox"
          checked={scopeConfirmed}
          onChange={(event) => onScopeConfirmedChange(event.target.checked)}
        />
        <span>
          I reviewed the staged file scope. The notebook will perform bounded discovery,
          fingerprint verification, and static assessment without generating code.
        </span>
      </label>
    </>
  );
}
