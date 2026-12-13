import { Panel, Pill, SimpleTable } from "@/components/assessment-ui";
import type { QueryRecord } from "@/hooks/use-query-records";
import { formatUsd } from "@/lib/capacity-planning";
import type { DatabricksSourceCapacitySummary } from "@/lib/databricks-source-capacity";
import { formatValue } from "@/lib/format-value";

function CostFigure({ label, value }: { label: string; value: number | null }) {
  return (
    <div>
      <p className="text-100 uppercase tracking-wider text-muted-foreground">{label}</p>
      <p className="mt-1 text-section-title font-semibold">{value != null ? formatUsd(value) : "—"}</p>
    </div>
  );
}

export function DatabricksCapacityPricing({ summary }: { summary: DatabricksSourceCapacitySummary }) {
  const { pricingIncluded, pricingUnmappedRuns, pricingUnmappedSkus, fabric1YMonthly, fabricPaygMonthly } = summary;
  if (pricingIncluded === "true" && fabric1YMonthly != null && fabricPaygMonthly != null) {
    return (
      <Panel
        title="Estimated Fabric vs. Databricks compute cost"
        subtitle="Compute-only USD comparison using the active pricing catalog (storage & network excluded)"
      >
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-5">
          <CostFigure label="Fabric 1Y RI / month" value={fabric1YMonthly} />
          <CostFigure label="Fabric PAYG / month" value={fabricPaygMonthly} />
          <CostFigure label="Databricks 1Y (obs.)" value={summary.sourceTotal1Y} />
          <CostFigure label="Databricks PAYG (obs.)" value={summary.sourceTotalPayg} />
          <CostFigure label="Databricks 3Y (obs.)" value={summary.sourceTotal3Y} />
        </div>
      </Panel>
    );
  }
  if (pricingIncluded === "partial") {
    return (
      <div className="rounded-xl border border-amber-500/60 bg-amber-500/10 p-4 text-200" role="note">
        <strong>Partial pricing coverage:</strong>{" "}
        {pricingUnmappedRuns} included run{pricingUnmappedRuns === 1 ? "" : "s"} use valid Azure
        Databricks VM SKU(s) without rates in the pricing catalog
        {pricingUnmappedSkus ? ` (${pricingUnmappedSkus})` : ""}. Fabric capacity sizing includes
        them using verified vCPU counts, while cost totals are withheld until rates are supplied.
      </div>
    );
  }
  return (
    <div className="rounded-xl border bg-card p-4 text-200 text-muted-foreground" role="note">
      Pricing is not available for this run. Supply complete pricing data to compare Fabric
      1-year/PAYG and Databricks DBU + VM compute costs.
    </div>
  );
}

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div><dt className="text-muted-foreground">{label}</dt><dd className="font-semibold">{children}</dd></div>
  );
}

export function DatabricksDemandEvidence({ summary }: { summary: DatabricksSourceCapacitySummary }) {
  return (
    <div className="grid gap-(--grid-gap) xl:grid-cols-2">
      <Panel title="Workload analyzed" subtitle={`Model v${summary.modelVersion}`}>
        <dl className="grid gap-3 sm:grid-cols-2 text-200">
          <Fact label="Job runs analyzed">{summary.modeledCount.toLocaleString()}</Fact>
          <Fact label="Invalid rows auto-excluded">{summary.invalidRuns.toLocaleString()}</Fact>
          {summary.incompleteRuns > 0 && (
            <Fact label="Incomplete rows ignored">{summary.incompleteRuns.toLocaleString()}</Fact>
          )}
          {summary.manuallyExcludedRuns > 0 && (
            <Fact label="Manually excluded (RunSettings)">{summary.manuallyExcludedRuns.toLocaleString()}</Fact>
          )}
          <Fact label="Observed Spark CU-hours">{summary.observedSparkCuHours.toFixed(2)} CU-h</Fact>
          <Fact label="Reported DBUs">{summary.reportedDBUs.toFixed(2)}</Fact>
          <Fact label="Active schedule coverage">{summary.scheduledHours.toFixed(2)} h</Fact>
        </dl>
      </Panel>
      <Panel title="Key demand evidence" subtitle="Observed concurrency & VM catalog resolution">
        <dl className="grid gap-3 sm:grid-cols-2 text-200">
          <Fact label="Peak average-allocation CUs">{summary.peakAverageCUs.toFixed(2)} CUs</Fact>
          <Fact label="Peak max-worker envelope CUs">{summary.peakMaximumCUs.toFixed(2)} CUs</Fact>
          <Fact label="Worst rolling 24h CU-hours">{summary.rolling24hCuHours.toFixed(2)} CU-h</Fact>
          <Fact label="Non-burst reference SKU">{summary.baseFitTier}</Fact>
          <Fact label="VM catalog mapping">
            {summary.vmMappingMethod === "embedded_vm_catalog"
              ? "Embedded VM catalog + Azure Databricks fallback"
              : "Built-in Azure Databricks VM catalog"}
          </Fact>
        </dl>
      </Panel>
    </div>
  );
}

export function DatabricksExcludedRows({
  excludedRows,
  excludedTruncated,
  invalidRuns,
}: {
  excludedRows: QueryRecord[];
  excludedTruncated: boolean;
  invalidRuns: number;
}) {
  if (excludedRows.length === 0) return null;
  return (
    <Panel
      title="Excluded Invalid Rows"
      subtitle={
        excludedTruncated || invalidRuns > excludedRows.length
          ? `Auto-excluded from all Fabric and Databricks calculations. Showing first ${excludedRows.length} of ${invalidRuns} invalid rows.`
          : "Auto-excluded from all Fabric and Databricks calculations. Fix source values on Job Inputs to include these executions."
      }
    >
      <SimpleTable
        records={excludedRows}
        columns={[
          { key: "SourceRow", label: "Row" },
          { key: "AssetName", label: "job_name", render: (row) => <strong>{formatValue(row.AssetName) || "—"}</strong> },
          { key: "Status", label: "Status", render: (row) => <Pill tone="warning">{formatValue(row.Status)}</Pill> },
          { key: "Reason", label: "Reason / action" },
          { key: "DriverNodeType", label: "driver_node_type" },
          { key: "StartTime", label: "start_time" },
          { key: "EndTime", label: "end_time" },
          { key: "MaxWorkers", label: "max_workers" },
          { key: "AvgWorkers", label: "avg_workers" },
          { key: "DBUs", label: "dbus" },
          { key: "CostUsd", label: "cost_usd" },
        ]}
      />
    </Panel>
  );
}
