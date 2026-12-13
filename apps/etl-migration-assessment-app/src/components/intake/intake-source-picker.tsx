import { FileUp } from "lucide-react";

import type { IntakeMode, SourceFamily } from "@/lib/intake-files";

const intakeModes = [
  ["files", "Files"],
  ["folder", "Browser folder"],
  ["sharepoint", "SharePoint folder"],
  ["onelake", "OneLake folder"],
] as const;

export function IntakeSourcePicker({
  sourceFamily,
  intakeMode,
  onSourceFamilyChange,
  onIntakeModeChange,
}: {
  sourceFamily: SourceFamily | "";
  intakeMode: IntakeMode;
  onSourceFamilyChange: (value: SourceFamily | "") => void;
  onIntakeModeChange: (mode: IntakeMode) => void;
}) {
  return (
    <>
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
          onChange={(event) => onSourceFamilyChange(event.target.value as SourceFamily | "")}
        >
          <option value="">Choose a source family</option>
          <option value="alteryx">Alteryx</option>
          <option value="informatica">Informatica PowerCenter or IDMC</option>
          <option value="databricks">Databricks</option>
        </select>
      </div>
      <div className="mt-4 grid gap-2 sm:grid-cols-2" aria-label="Intake method">
        {intakeModes.map(([mode, label]) => (
          <button
            key={mode}
            type="button"
            aria-pressed={intakeMode === mode}
            className={`rounded-lg border px-3 py-2 text-left text-200 font-semibold ${
              intakeMode === mode ? "border-brand bg-muted" : "hover:bg-hover"
            }`}
            onClick={() => onIntakeModeChange(mode)}
          >
            {label}
          </button>
        ))}
      </div>
    </>
  );
}
