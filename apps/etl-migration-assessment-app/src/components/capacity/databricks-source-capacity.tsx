import { Panel, Pill } from "@/components/assessment-ui";
import {
  DatabricksCapacityPricing,
  DatabricksDemandEvidence,
  DatabricksExcludedRows,
} from "@/components/capacity/databricks-capacity-details";
import type { QueryRecord } from "@/hooks/use-query-records";
import {
  databricksInvalidRowsCsvColumns,
  parseDatabricksSourceCapacity,
} from "@/lib/databricks-source-capacity";
import { downloadCsv, downloadJson } from "@/lib/download";

const exportButtonClass =
  "rounded-lg border bg-background px-3 py-2 text-200 font-semibold hover:bg-hover";

/** Databricks Spark sizing sections; rendered inside the capacity PageFrame. */
export function DatabricksSourceCapacity({
  runId,
  records,
  excludedRows,
  excludedTruncated,
}: {
  runId: string;
  records: QueryRecord[];
  excludedRows: QueryRecord[];
  excludedTruncated: boolean;
}) {
  const summary = parseDatabricksSourceCapacity(records[0]);
  const { status, statusDetail, recommendedTier, balancedTier, peakTier, baseFitTier, invalidRuns, incompleteRuns } =
    summary;

  return (
    <>
      <div className="flex flex-wrap justify-end gap-2">
        <button
          type="button"
          className={exportButtonClass}
          onClick={() =>
            downloadJson("databricks-source-capacity.json", {
              runId,
              sourceCapacity: records,
              excludedRows,
            })
          }
        >
          Export Source Capacity JSON
        </button>
        {excludedRows.length > 0 && (
          <button
            type="button"
            className={exportButtonClass}
            onClick={() =>
              downloadCsv("databricks-invalid-rows.csv", databricksInvalidRowsCsvColumns, excludedRows)
            }
          >
            Export Invalid Rows CSV
          </button>
        )}
      </div>

      <div className="rounded-xl border border-brand bg-card p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <strong>
            Projected F-SKU (Balanced): {balancedTier !== "N/A" ? balancedTier : recommendedTier}
          </strong>
          <Pill tone={status === "provisional" ? "warning" : "danger"}>
            {status === "provisional" ? "Pilot before purchase" : status}
          </Pill>
        </div>
        <p className="mt-1 text-200 text-muted-foreground">
          Balanced provides midpoint operational headroom between Smoothed Minimum
          and Peak overlapping demand.
          {statusDetail ? ` Status: ${statusDetail}.` : ""}
        </p>
      </div>

      {invalidRuns > 0 && (
        <div className="rounded-xl border border-amber-500/60 bg-amber-500/10 p-4 text-200" role="alert">
          <strong>
            {invalidRuns} invalid row{invalidRuns === 1 ? "" : "s"} auto-excluded
          </strong>
          <span className="ml-1 text-muted-foreground">
            — Excluded rows contribute zero DBUs, cost, CU-hours, and VM allocations.
            Review the Excluded Invalid Rows table below and fix source values on Job Inputs.
          </span>
        </div>
      )}

      {incompleteRuns > 0 && (
        <div className="rounded-xl border bg-card p-4 text-200" role="note">
          <strong>
            {incompleteRuns} incomplete input row{incompleteRuns === 1 ? "" : "s"} ignored
          </strong>
          <span className="ml-1 text-muted-foreground">
            — Half-entered or blank rows awaiting input do not affect Fabric or Databricks results.
          </span>
        </div>
      )}

      <div className="grid gap-(--grid-gap) md:grid-cols-3">
        <TierPanel
          title="Smoothed Minimum"
          subtitle="Largest job & worst 24h rolling window under burst"
          tier={recommendedTier}
          requiredCUs={summary.optimizedCUs}
        />
        <TierPanel
          title="Balanced"
          subtitle="Midpoint between smoothed minimum and peak concurrency"
          tier={balancedTier}
          requiredCUs={summary.balancedCUs}
        />
        <TierPanel
          title="Peak"
          subtitle={`Maximum overlapping demand · Non-burst ref: ${baseFitTier}`}
          tier={peakTier}
          requiredCUs={summary.peakCUs}
        />
      </div>

      <DatabricksCapacityPricing summary={summary} />
      <DatabricksDemandEvidence summary={summary} />
      <DatabricksExcludedRows
        excludedRows={excludedRows}
        excludedTruncated={excludedTruncated}
        invalidRuns={invalidRuns}
      />
    </>
  );
}

function TierPanel({
  title,
  subtitle,
  tier,
  requiredCUs,
}: {
  title: string;
  subtitle: string;
  tier: string;
  requiredCUs: number;
}) {
  return (
    <Panel title={title} subtitle={subtitle}>
      <div className="flex items-end justify-between gap-3">
        <div>
          <span className="text-page-title font-semibold">{tier}</span>
          <p className="text-200 text-muted-foreground">{requiredCUs.toFixed(2)} required CUs</p>
        </div>
        <Pill tone="warning">{title}</Pill>
      </div>
    </Panel>
  );
}
