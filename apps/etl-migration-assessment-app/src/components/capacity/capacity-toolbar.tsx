const secondaryButtonClass =
  "rounded-lg border bg-background px-3 py-2 text-200 font-semibold hover:bg-hover";

export function CapacityToolbar({
  canExport,
  savedNotice,
  onExportCsv,
  onExportJson,
  onReset,
  onSave,
}: {
  canExport: boolean;
  savedNotice: string;
  onExportCsv: () => void;
  onExportJson: () => void;
  onReset: () => void;
  onSave: () => void;
}) {
  return (
    <>
      <div className="flex flex-wrap justify-end gap-2">
        <button type="button" className={secondaryButtonClass} disabled={!canExport} onClick={onExportCsv}>
          Export CSV
        </button>
        <button type="button" className={secondaryButtonClass} disabled={!canExport} onClick={onExportJson}>
          Export JSON
        </button>
        <button type="button" className={secondaryButtonClass} onClick={onReset}>
          Reset assumptions
        </button>
        <button
          type="button"
          className="rounded-lg bg-brand px-3 py-2 text-200 font-semibold text-on-brand"
          onClick={onSave}
        >
          Save assumptions
        </button>
      </div>
      {savedNotice && <p className="text-right text-200 text-muted-foreground" role="status">{savedNotice}</p>}
    </>
  );
}
