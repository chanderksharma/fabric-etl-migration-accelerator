import { Plus } from "lucide-react";

import type { WorkflowMetadataInput } from "@/lib/intake-files";

const fields = [
  { key: "workflowPath", idPrefix: "workflow-key", label: "Workflow key", maxLength: 512 },
  { key: "businessDomain", idPrefix: "workflow-domain", label: "Business domain", maxLength: 256 },
  { key: "businessOwner", idPrefix: "workflow-owner", label: "Owner", maxLength: 256 },
] as const;

export function WorkflowMetadataOverrides({
  entries,
  onAdd,
  onUpdate,
}: {
  entries: WorkflowMetadataInput[];
  onAdd: () => void;
  onUpdate: (index: number, patch: Partial<WorkflowMetadataInput>) => void;
}) {
  return (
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
          onClick={onAdd}
        >
          <Plus className="icon-size-200" />
          Add workflow key
        </button>
      </div>
      <div className="mt-4 space-y-3">
        {entries.map((item, index) => (
          <div
            key={index}
            className="grid gap-3 rounded-lg bg-muted p-3 md:grid-cols-3"
          >
            {fields.map((field) => (
              <div key={field.key}>
                <label className="text-100 font-semibold" htmlFor={`${field.idPrefix}-${index}`}>
                  {field.label}
                </label>
                <input
                  id={`${field.idPrefix}-${index}`}
                  className="mt-1 w-full rounded-lg border bg-background px-3 py-2 text-200"
                  maxLength={field.maxLength}
                  value={item[field.key]}
                  onChange={(event) => onUpdate(index, { [field.key]: event.target.value })}
                />
              </div>
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}
