import { Panel } from "@/components/assessment-ui";
import type { CapacityWorkflowEstimate, SparkBillingMode } from "@/lib/capacity-estimate";
import { componentBreakdown, sparkVcoreOptions, type CapacityOverride } from "@/lib/capacity-planning";
import { implementationRoute } from "@/lib/implementation-route";

const columnLabels = [
  "Workflow",
  "Refresh (min)",
  "Rows/run",
  "Spark vCores",
  "Notebook runtime (s)",
  "Basis",
  "CU-s/run",
  "Monthly CU-h",
];

type UpdateOverride = (workflowPath: string, patch: Partial<CapacityOverride>) => void;

export function WorkflowCapacityTable({
  workflows,
  billingMode,
  onUpdateOverride,
}: {
  workflows: CapacityWorkflowEstimate[];
  billingMode: SparkBillingMode;
  onUpdateOverride: UpdateOverride;
}) {
  return (
    <Panel
      title="Workflow capacity contributions"
      subtitle="Per-workflow overrides are saved locally for this browser and selected run"
    >
      <div className="overflow-x-auto">
        <table className="w-full border-separate border-spacing-0 text-left text-200">
          <thead>
            <tr>
              {columnLabels.map((label) => (
                <th className="border-b p-3" key={label}>{label}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {workflows.map((item) => (
              <WorkflowCapacityRow
                key={item.workflowPath}
                item={item}
                billingMode={billingMode}
                onUpdateOverride={onUpdateOverride}
              />
            ))}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}

function WorkflowCapacityRow({
  item,
  billingMode,
  onUpdateOverride,
}: {
  item: CapacityWorkflowEstimate;
  billingMode: SparkBillingMode;
  onUpdateOverride: UpdateOverride;
}) {
  const usesNotebook = !item.excluded && item.targetComponents.includes("Fabric Notebook");
  const breakdown = componentBreakdown(item, billingMode);
  return (
    <tr className={item.excluded ? "opacity-65" : ""}>
      <td className="border-b p-3">
        <strong>{item.workflowPath}</strong>
        <span className="block text-muted-foreground">{implementationRoute(item.recommendedTarget)}</span>
        {item.exclusionReason && (
          <span className="block text-100 text-muted-foreground">{item.exclusionReason}</span>
        )}
      </td>
      <td className="border-b p-3">
        <input
          aria-label={`Refresh interval for ${item.workflowPath}`}
          type="number"
          min={1}
          max={1440}
          disabled={item.excluded}
          className="w-24 rounded border bg-background p-2 disabled:opacity-50"
          value={item.refreshIntervalMinutes}
          onChange={(event) => onUpdateOverride(item.workflowPath, { refreshIntervalMinutes: Number(event.target.value) || 1 })}
        />
      </td>
      <td className="border-b p-3">
        <input
          aria-label={`Source rows for ${item.workflowPath}`}
          type="number"
          min={1}
          disabled={item.excluded}
          className="w-32 rounded border bg-background p-2 disabled:opacity-50"
          value={item.sourceRowsPerRun}
          onChange={(event) => onUpdateOverride(item.workflowPath, { sourceRowsPerRun: Number(event.target.value) || 1 })}
        />
      </td>
      <td className="border-b p-3">
        <select
          aria-label={`Spark vCores for ${item.workflowPath}`}
          disabled={!usesNotebook}
          className="rounded border bg-background p-2 disabled:opacity-50"
          value={item.sparkVcores}
          onChange={(event) => onUpdateOverride(item.workflowPath, { sparkVcores: Number(event.target.value) })}
        >
          {sparkVcoreOptions.map((value) => <option key={value}>{value}</option>)}
        </select>
      </td>
      <td className="border-b p-3">
        {usesNotebook ? (
          <input
            aria-label={`Notebook runtime seconds for ${item.workflowPath}`}
            type="number"
            min={1}
            max={86400}
            placeholder={
              item.effectiveNotebookRuntimeSeconds != null
                ? `Auto (${Math.round(item.effectiveNotebookRuntimeSeconds)}s)`
                : "Auto"
            }
            className="w-28 rounded border bg-background p-2"
            value={item.notebookRuntimeSeconds ?? ""}
            onChange={(event) => {
              const raw = event.target.value.trim();
              onUpdateOverride(item.workflowPath, {
                notebookRuntimeSeconds: raw === "" ? null : Number(raw) || null,
              });
            }}
          />
        ) : (
          <span className="text-muted-foreground">—</span>
        )}
      </td>
      <td className="border-b p-3">{item.basis}</td>
      <td className="border-b p-3">
        <div>{item.cuSecondsPerRun.toFixed(1)}</div>
        {breakdown && <span className="block text-100 text-muted-foreground">{breakdown}</span>}
      </td>
      <td className="border-b p-3">{item.monthlyCuHours.toFixed(2)}</td>
    </tr>
  );
}
