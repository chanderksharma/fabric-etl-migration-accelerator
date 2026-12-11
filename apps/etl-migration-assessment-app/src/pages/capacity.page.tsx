import { useMemo, useState } from "react";

import { DataState, Panel, Pill, SimpleTable } from "@/components/assessment-ui";
import { useAssessmentRunContext } from "@/hooks/assessment-run.context";
import { useQueryRecords, type QueryRecord } from "@/hooks/use-query-records";
import {
  defaultCapacitySettings,
  estimateCapacity,
  type CapacityProfileMetrics,
  type CapacitySettings,
  type SparkBillingMode,
} from "@/lib/capacity-estimate";
import { downloadCsv, downloadJson } from "@/lib/download";
import { formatValue } from "@/lib/format-value";
import { implementationRoute } from "@/lib/implementation-route";
import { PageFrame } from "@/pages/portfolio.page";
import { workflows } from "@/queries";

type CapacityOverrides = Record<string, {
  refreshIntervalMinutes: number;
  sourceRowsPerRun: number;
  sparkVcores: number;
  notebookRuntimeSeconds?: number | null;
}>;

const usdFormatter = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
});

function formatUsd(value: number): string {
  return usdFormatter.format(value);
}

function componentBreakdown(
  item: {
    dataflowCuSecondsPerRun: number;
    notebookCuSecondsPerRun: number;
    pipelineCuSecondsPerRun: number;
  },
  billingMode: SparkBillingMode,
): string {
  const parts: string[] = [];
  if (item.dataflowCuSecondsPerRun > 0) {
    parts.push(`DF ${item.dataflowCuSecondsPerRun.toFixed(0)}`);
  }
  if (item.notebookCuSecondsPerRun > 0) {
    parts.push(
      `NB ${item.notebookCuSecondsPerRun.toFixed(0)}${billingMode === "autoscale" ? " (Autoscale)" : ""}`,
    );
  }
  if (item.pipelineCuSecondsPerRun > 0) {
    parts.push(`PL ${item.pipelineCuSecondsPerRun.toFixed(0)}`);
  }
  return parts.join(" · ");
}

interface SavedCapacityScenario {
  settings: CapacitySettings;
  overrides: CapacityOverrides;
}

export function CapacityPage() {
  const { activeRunId, runs, revision } = useAssessmentRunContext();
  const runId = activeRunId ?? runs[0]?.runId ?? "latest";
  return <CapacityPageForRun key={`${runId}:${revision}`} runId={runId} />;
}

function CapacityPageForRun({ runId }: { runId: string }) {
  const workflowQuery = useQueryRecords(workflows.register);
  const profileQuery = useQueryRecords(workflows.capacityProfiles);
  const sourceCapacityQuery = useQueryRecords(workflows.sourceCapacity);
  const sourceExcludedQuery = useQueryRecords(workflows.sourceCapacityExcluded);
  const storageKey = `etl-capacity-scenario:${runId}`;
  const saved = loadCapacityScenario(storageKey);
  const [settings, setSettings] = useState<CapacitySettings>(
    saved?.settings ?? defaultCapacitySettings,
  );
  const [overrides, setOverrides] = useState<CapacityOverrides>(saved?.overrides ?? {});
  const [savedNotice, setSavedNotice] = useState("");

  const profileByKey = useMemo(() => {
    const map = new Map<unknown, CapacityProfileMetrics>();
    for (const record of profileQuery.records) {
      map.set(record.WorkflowKey, {
        profileKind: String(record.ProfileKind ?? "alteryx"),
        targetComponents: String(record.TargetComponents ?? ""),
        complexityUnits: Number(record.ComplexityUnits ?? 0),
        destCount: Number(record.DestCount ?? 0),
        heavySteps: Number(record.HeavySteps ?? 0),
        notebookSteps: Number(record.NotebookSteps ?? 0),
        pipelineSteps: Number(record.PipelineSteps ?? 0),
        totalSteps: Number(record.TotalSteps ?? 0),
        coveredByLinkedMapping: Boolean(record.CoveredByLinkedMapping),
      });
    }
    return map;
  }, [profileQuery.records]);

  const estimate = useMemo(
    () =>
      estimateCapacity(
        workflowQuery.records.map((record) => ({
          workflowPath: String(record.WorkflowPath ?? ""),
          recommendedTarget: String(record.RecommendedTarget ?? ""),
          toolCount: Number(record.ToolCount ?? 0),
          complexityScore: Number(record.ComplexityScore ?? 0),
          profile: profileByKey.get(record.WorkflowKey),
          ...overrides[String(record.WorkflowPath ?? "")],
        })),
        settings,
      ),
    [overrides, profileByKey, settings, workflowQuery.records],
  );

  const hasDatabricksWorkflows = workflowQuery.records.some(
    (record) => String(record.SourcePlatform ?? "").toLowerCase() === "databricks",
  );

  if (sourceCapacityQuery.isLoading && (hasDatabricksWorkflows || !profileByKey.size)) {
    return (
      <PageFrame
        title="Capacity planning"
        subtitle="Loading capacity recommendations for the selected assessment run."
      >
        <DataState isLoading error={undefined} empty={false} />
      </PageFrame>
    );
  }

  if (sourceCapacityQuery.error && hasDatabricksWorkflows) {
    return (
      <PageFrame
        title="Capacity planning"
        subtitle="Databricks Spark capacity sizing and data-quality diagnostics."
      >
        <DataState isLoading={false} error={sourceCapacityQuery.error} empty={false} />
      </PageFrame>
    );
  }

  if (sourceCapacityQuery.records.length > 0) {
    return (
      <DatabricksSourceCapacityView
        runId={runId}
        records={sourceCapacityQuery.records}
        excludedRows={sourceExcludedQuery.records}
        excludedTruncated={sourceExcludedQuery.truncated}
      />
    );
  }

  const rows = estimate.workflows.map((item) => ({
    WorkflowPath: item.workflowPath,
    RecommendedTarget: item.recommendedTarget,
    Basis: item.basis,
    ExcludedReason: item.exclusionReason ?? "",
    NotebookRuntimeSeconds: item.effectiveNotebookRuntimeSeconds ?? "",
    DataflowCu: item.dataflowCuSecondsPerRun,
    NotebookCu: item.notebookCuSecondsPerRun,
    PipelineCu: item.pipelineCuSecondsPerRun,
    CuSeconds: item.cuSecondsPerRun,
    MonthlyCuHours: item.monthlyCuHours,
    RefreshIntervalMinutes: item.refreshIntervalMinutes,
    SourceRowsPerRun: item.sourceRowsPerRun,
    SparkVcores: item.sparkVcores,
  }));

  const hasStaticProfiles = profileByKey.size > 0;
  const modeledCount = estimate.workflows.length - estimate.excludedCount;
  const balancedScenario = estimate.scenarios.find(
    (scenario) => scenario.name === "Balance",
  ) ?? estimate.scenarios[0];

  return (
    <PageFrame
      title="Capacity planning"
      subtitle="Calibrated Fabric Dataflow Gen2, Notebook, and Pipeline sizing from static workflow profiles."
    >
      <div className="flex flex-wrap justify-end gap-2">
        <button
          type="button"
          className="rounded-lg border bg-background px-3 py-2 text-200 font-semibold hover:bg-hover"
          disabled={!rows.length}
          onClick={() => downloadCsv(
            "capacity-estimate.csv",
            [
              "WorkflowPath",
              "RecommendedTarget",
              "Basis",
              "RefreshIntervalMinutes",
              "SourceRowsPerRun",
              "SparkVcores",
              "NotebookRuntimeSeconds",
              "DataflowCu",
              "NotebookCu",
              "PipelineCu",
              "CuSeconds",
              "MonthlyCuHours",
              "ExcludedReason",
            ],
            rows,
          )}
        >
          Export CSV
        </button>
        <button
          type="button"
          className="rounded-lg border bg-background px-3 py-2 text-200 font-semibold hover:bg-hover"
          disabled={!rows.length}
          onClick={() => downloadJson("capacity-estimate.json", {
            runId,
            settings,
            overrides,
            estimate,
          })}
        >
          Export JSON
        </button>
        <button
          type="button"
          className="rounded-lg border bg-background px-3 py-2 text-200 font-semibold hover:bg-hover"
          onClick={() => {
            setSettings(defaultCapacitySettings);
            setOverrides({});
            localStorage.removeItem(storageKey);
            setSavedNotice("Capacity assumptions reset to model defaults.");
          }}
        >
          Reset assumptions
        </button>
        <button
          type="button"
          className="rounded-lg bg-brand px-3 py-2 text-200 font-semibold text-on-brand"
          onClick={() => {
            localStorage.setItem(storageKey, JSON.stringify({ settings, overrides }));
            setSavedNotice("Capacity assumptions saved in this browser for the selected run.");
          }}
        >
          Save assumptions
        </button>
      </div>
      {savedNotice && <p className="text-right text-200 text-muted-foreground" role="status">{savedNotice}</p>}
      <div className="rounded-xl border border-brand bg-card p-5">
        <strong>
          {balancedScenario
            ? `Projected F-SKU (Balanced): ${balancedScenario.recommendedSku}`
            : "Capacity estimate unavailable"}
        </strong>
        <p className="mt-1 text-200 text-muted-foreground">
          {hasStaticProfiles
            ? "Balanced adds operational surge headroom and moderate concurrent batch overlap on the F-SKU ladder. Dataflow Gen2 estimates use persisted static complexity and heavy-step profiles (model v3.3.0); other routes use heuristic assumptions."
            : "Persisted static capacity profiles were not found for this run; falling back to normalized workflow counts. Run an assessment with the updated notebook to enable calibrated profile sizing."}
        </p>
      </div>

      <Panel title="Operational assumptions" subtitle="Adjust schedule, volume, Spark sizing, and capacity utilization for interactive F-SKU scenarios">
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4 xl:grid-cols-8">
          <label className="text-200 font-semibold">
            Refresh schedule
            <select
              className="mt-1 w-full rounded-lg border bg-background p-2.5 font-normal"
              value={settings.refreshIntervalMinutes}
              onChange={(event) =>
                setSettings((prev) => ({ ...prev, refreshIntervalMinutes: Number(event.target.value) }))
              }
            >
              <option value={1440}>Daily (1,440 min)</option>
              <option value={720}>Twice daily (720 min)</option>
              <option value={360}>Every 6 hours</option>
              <option value={60}>Hourly (60 min)</option>
            </select>
          </label>
          <label className="text-200 font-semibold">
            Source rows / run
            <input
              type="number"
              min={1}
              step={1000}
              className="mt-1 w-full rounded-lg border bg-background p-2.5 font-normal"
              value={settings.sourceRowsPerRun}
              onChange={(event) =>
                setSettings((prev) => ({ ...prev, sourceRowsPerRun: Number(event.target.value) || 1 }))
              }
            />
          </label>
          <label className="text-200 font-semibold">
            Spark vCores
            <select
              className="mt-1 w-full rounded-lg border bg-background p-2.5 font-normal"
              value={settings.sparkVcores}
              onChange={(event) =>
                setSettings((prev) => ({ ...prev, sparkVcores: Number(event.target.value) }))
              }
            >
              {[4, 8, 16, 32, 64].map((vcores) => (
                <option key={vcores} value={vcores}>
                  {vcores} vCores
                </option>
              ))}
            </select>
          </label>
          <label className="text-200 font-semibold">
            Spark billing
            <select
              className="mt-1 w-full rounded-lg border bg-background p-2.5 font-normal"
              value={settings.sparkBillingMode}
              onChange={(event) =>
                setSettings((prev) => ({ ...prev, sparkBillingMode: event.target.value as SparkBillingMode }))
              }
            >
              <option value="capacity">Capacity F-SKU</option>
              <option value="autoscale">Autoscale Spark</option>
            </select>
          </label>
          <label className="text-200 font-semibold">
            Days / month
            <input
              type="number"
              min={1}
              max={366}
              className="mt-1 w-full rounded-lg border bg-background p-2.5 font-normal"
              value={settings.daysPerMonth}
              onChange={(event) =>
                setSettings((prev) => ({ ...prev, daysPerMonth: Number(event.target.value) || 31 }))
              }
            />
          </label>
          <label className="text-200 font-semibold">
            Utilization (%)
            <input
              type="number"
              min={10}
              max={100}
              className="mt-1 w-full rounded-lg border bg-background p-2.5 font-normal"
              value={Math.round(settings.targetUtilization * 100)}
              onChange={(event) =>
                setSettings((prev) => ({
                  ...prev,
                  targetUtilization: Math.min(Math.max(Number(event.target.value) || 80, 10), 100) / 100,
                }))
              }
            />
          </label>
          <label className="text-200 font-semibold">
            Interactive users
            <input
              type="number"
              min={0}
              max={10_000}
              className="mt-1 w-full rounded-lg border bg-background p-2.5 font-normal"
              value={settings.interactiveUsers}
              onChange={(event) =>
                setSettings((prev) => ({ ...prev, interactiveUsers: Number(event.target.value) || 0 }))
              }
            />
          </label>
          <label className="text-200 font-semibold">
            Peak overlap (%)
            <input
              type="number"
              min={5}
              max={100}
              step={5}
              className="mt-1 w-full rounded-lg border bg-background p-2.5 font-normal"
              value={settings.peakConcurrencyPercent}
              onChange={(event) =>
                setSettings((prev) => ({
                  ...prev,
                  peakConcurrencyPercent: Math.min(Math.max(Number(event.target.value) || 25, 5), 100),
                }))
              }
            />
          </label>
        </div>
      </Panel>

      <DataState isLoading={workflowQuery.isLoading} error={workflowQuery.error} empty={!workflowQuery.records.length} />
      {!!workflowQuery.records.length && (
        <>
          <div className="grid gap-(--grid-gap) md:grid-cols-3">
            {estimate.scenarios.map((scenario) => (
              <Panel
                key={scenario.name}
                title={
                  scenario.name === "Optimized"
                    ? "Smoothed Minimum"
                    : scenario.name === "Balance"
                      ? "Balanced"
                      : "Peak"
                }
                subtitle={`Every ${settings.refreshIntervalMinutes} min · ${settings.sourceRowsPerRun.toLocaleString()} rows/run`}
              >
                <div className="flex items-end justify-between gap-3">
                  <div>
                    <span className="text-page-title font-semibold">{scenario.recommendedSku}</span>
                    <p className="text-200 text-muted-foreground">{scenario.requiredCu.toFixed(2)} required CUs</p>
                    <p className="text-200 text-muted-foreground">
                      {scenario.oneYearRiMonthlyUsd != null && scenario.paygMonthlyUsd != null
                        ? `1-year ${formatUsd(scenario.oneYearRiMonthlyUsd)}/month · PAYG ${formatUsd(scenario.paygMonthlyUsd)}/month`
                        : "Price not available in pricing catalog"}
                    </p>
                  </div>
                  <Pill tone="warning">
                    {scenario.name === "Optimized" ? "Smoothed Minimum" : scenario.name === "Balance" ? "Balanced" : "Peak"}
                  </Pill>
                </div>
              </Panel>
            ))}
          </div>
          <div className="grid gap-(--grid-gap) xl:grid-cols-3">
            <Panel title="Monthly base demand" subtitle={`${settings.daysPerMonth} days/month (${settings.sparkBillingMode} Spark)`}>
              <p className="text-page-title font-semibold">{estimate.monthlyCuHours.toFixed(1)}</p>
              <p className="text-200 text-muted-foreground">
                CU-hours across modeled workflows
                {settings.sparkBillingMode === "autoscale"
                  ? ` (+ ${estimate.autoscaleSparkMonthlyCuHours.toFixed(1)} Autoscale Spark CU-h)`
                  : ""}
              </p>
            </Panel>
            <Panel title="Coverage" subtitle="Persisted static profile match">
              <p className="text-page-title font-semibold">{modeledCount}</p>
              <p className="text-200 text-muted-foreground">
                {estimate.calibratedCount} calibrated · {estimate.heuristicCount} heuristic
                {estimate.excludedCount > 0 ? ` · ${estimate.excludedCount} covered/excluded` : ""}
              </p>
            </Panel>
            <Panel title="Model basis" subtitle="Capacity model v3.3.0">
              <p className="text-page-title font-semibold">{hasStaticProfiles ? "Calibrated" : "Heuristic"}</p>
              <p className="text-200 text-muted-foreground">
                {estimate.pricingRegion} · {estimate.pricingBasis} · {estimate.pricingSource}
              </p>
            </Panel>
          </div>
          <Panel
            title="Workflow capacity contributions"
            subtitle="Per-workflow overrides are saved locally for this browser and selected run"
          >
            <div className="overflow-x-auto">
              <table className="w-full border-separate border-spacing-0 text-left text-200">
                <thead>
                  <tr>
                    {["Workflow", "Refresh (min)", "Rows/run", "Spark vCores", "Notebook runtime (s)", "Basis", "CU-s/run", "Monthly CU-h"].map((label) => (
                      <th className="border-b p-3" key={label}>{label}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {estimate.workflows.map((item) => {
                    const usesNotebook = !item.excluded && item.targetComponents.includes("Fabric Notebook");
                    const breakdown = componentBreakdown(item, settings.sparkBillingMode);
                    return (
                      <tr key={item.workflowPath} className={item.excluded ? "opacity-65" : ""}>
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
                            onChange={(event) => updateOverride(item.workflowPath, { refreshIntervalMinutes: Number(event.target.value) || 1 })}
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
                            onChange={(event) => updateOverride(item.workflowPath, { sourceRowsPerRun: Number(event.target.value) || 1 })}
                          />
                        </td>
                        <td className="border-b p-3">
                          <select
                            aria-label={`Spark vCores for ${item.workflowPath}`}
                            disabled={!usesNotebook}
                            className="rounded border bg-background p-2 disabled:opacity-50"
                            value={item.sparkVcores}
                            onChange={(event) => updateOverride(item.workflowPath, { sparkVcores: Number(event.target.value) })}
                          >
                            {[4, 8, 16, 32, 64].map((value) => <option key={value}>{value}</option>)}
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
                                updateOverride(item.workflowPath, {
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
                  })}
                </tbody>
              </table>
            </div>
          </Panel>
          <Panel title="Assumptions and limitations">
            <ul className="space-y-2 text-200 text-muted-foreground">
              <li>Calibrated Dataflow Gen2 curve uses persisted static complexity units, heavy steps, and output counts</li>
              <li>Notebook ({settings.sparkVcores / 2} Spark CUs), Pipeline, and Manual rework routes use heuristic assumptions</li>
              <li>Smoothed Minimum uses Fabric 24-hour background smoothing plus hourly-staggered concurrency under native burst ceilings (12× Dataflow/engine burst, 3× Spark burst vCores); Balanced adds moderate batch overlap on the F-SKU ladder; Peak sizes for {settings.peakConcurrencyPercent}% concurrent overlap and peak-day surge</li>
              <li>Storage, network egress, and Microsoft Fabric pricing remain excluded</li>
            </ul>
          </Panel>
        </>
      )}
    </PageFrame>
  );

  function updateOverride(
    workflowPath: string,
    patch: Partial<CapacityOverrides[string]>,
  ) {
    setOverrides((current) => ({
      ...current,
      [workflowPath]: {
        refreshIntervalMinutes:
          current[workflowPath]?.refreshIntervalMinutes ?? settings.refreshIntervalMinutes,
        sourceRowsPerRun:
          current[workflowPath]?.sourceRowsPerRun ?? settings.sourceRowsPerRun,
        sparkVcores: current[workflowPath]?.sparkVcores ?? settings.sparkVcores,
        notebookRuntimeSeconds: current[workflowPath]?.notebookRuntimeSeconds ?? null,
        ...patch,
      },
    }));
    setSavedNotice("");
  }
}

function DatabricksSourceCapacityView({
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
  const primary = records[0];
  const status = String(primary.Status || "provisional");
  const statusDetail = String(primary.StatusDetail ?? "");
  const recommendedTier = String(primary.RecommendedTier || "Blocked");
  const balancedTier = String(primary.BalancedTier || "N/A");
  const peakTier = String(primary.PeakTier || "N/A");
  const baseFitTier = String(primary.BaseFitTier || "N/A");
  const optimizedCUs = Number(primary.OptimizedRequiredCUs ?? 0);
  const balancedCUs = Number(primary.BalancedRequiredCUs ?? 0);
  const peakCUs = Number(primary.PeakRequiredCUs ?? 0);
  const modeledCount = Number(primary.ModeledCount ?? 0);
  const excludedCount = Number(primary.ExcludedCount ?? 0);
  const invalidRuns = Number(primary.InvalidRuns ?? excludedCount);
  const incompleteRuns = Number(primary.IncompleteRuns ?? 0);
  const manuallyExcludedRuns = Number(primary.ManuallyExcludedRuns ?? 0);
  const observedSparkCuHours = Number(primary.ObservedSparkCuHours ?? 0);
  const peakAverageCUs = Number(primary.PeakAverageCUs ?? 0);
  const peakMaximumCUs = Number(primary.PeakMaximumCUs ?? 0);
  const rolling24hCuHours = Number(primary.Rolling24hCuHours ?? 0);
  const reportedDBUs = Number(primary.ReportedDBUs ?? 0);
  const scheduledHours = Number(primary.ScheduledHours ?? 0);
  const pricingIncluded = String(primary.PricingIncluded ?? "false");
  const pricingUnmappedRuns = Number(primary.PricingUnmappedRuns ?? 0);
  const pricingUnmappedSkus = String(primary.PricingUnmappedSkus ?? "");
  const fabric1YMonthly = primary.Fabric1YMonthlyUsd != null ? Number(primary.Fabric1YMonthlyUsd) : null;
  const fabricPaygMonthly = primary.FabricPaygMonthlyUsd != null ? Number(primary.FabricPaygMonthlyUsd) : null;
  const sourceTotal1Y = primary.SourceTotal1YUsd != null ? Number(primary.SourceTotal1YUsd) : null;
  const sourceTotalPayg = primary.SourceTotalPaygUsd != null ? Number(primary.SourceTotalPaygUsd) : null;
  const sourceTotal3Y = primary.SourceTotal3YUsd != null ? Number(primary.SourceTotal3YUsd) : null;
  const vmMappingMethod = String(primary.VmMappingMethod ?? "");
  const modelVersion = String(primary.ModelVersion ?? "1.3.0");

  return (
    <PageFrame
      title="Capacity planning"
      subtitle="Databricks job telemetry translated into an observed-period Fabric Spark starting capacity with automatic invalid-row exclusion."
    >
      <div className="flex flex-wrap justify-end gap-2">
        <button
          type="button"
          className="rounded-lg border bg-background px-3 py-2 text-200 font-semibold hover:bg-hover"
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
            className="rounded-lg border bg-background px-3 py-2 text-200 font-semibold hover:bg-hover"
            onClick={() =>
              downloadCsv(
                "databricks-invalid-rows.csv",
                [
                  "SourcePath",
                  "SourceRow",
                  "AssetName",
                  "Status",
                  "Reason",
                  "StartTime",
                  "EndTime",
                  "DriverNodeType",
                  "MaxWorkers",
                  "AvgWorkers",
                  "DBUs",
                  "CostUsd",
                ],
                excludedRows,
              )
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
        <Panel title="Smoothed Minimum" subtitle="Largest job & worst 24h rolling window under burst">
          <div className="flex items-end justify-between gap-3">
            <div>
              <span className="text-page-title font-semibold">{recommendedTier}</span>
              <p className="text-200 text-muted-foreground">{optimizedCUs.toFixed(2)} required CUs</p>
            </div>
            <Pill tone="warning">Smoothed Minimum</Pill>
          </div>
        </Panel>
        <Panel title="Balanced" subtitle="Midpoint between smoothed minimum and peak concurrency">
          <div className="flex items-end justify-between gap-3">
            <div>
              <span className="text-page-title font-semibold">{balancedTier}</span>
              <p className="text-200 text-muted-foreground">{balancedCUs.toFixed(2)} required CUs</p>
            </div>
            <Pill tone="warning">Balanced</Pill>
          </div>
        </Panel>
        <Panel title="Peak" subtitle={`Maximum overlapping demand · Non-burst ref: ${baseFitTier}`}>
          <div className="flex items-end justify-between gap-3">
            <div>
              <span className="text-page-title font-semibold">{peakTier}</span>
              <p className="text-200 text-muted-foreground">{peakCUs.toFixed(2)} required CUs</p>
            </div>
            <Pill tone="warning">Peak</Pill>
          </div>
        </Panel>
      </div>

      {pricingIncluded === "true" && fabric1YMonthly != null && fabricPaygMonthly != null ? (
        <Panel
          title="Estimated Fabric vs. Databricks compute cost"
          subtitle="Compute-only USD comparison using the active pricing catalog (storage & network excluded)"
        >
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-5">
            <div>
              <p className="text-100 uppercase tracking-wider text-muted-foreground">Fabric 1Y RI / month</p>
              <p className="mt-1 text-section-title font-semibold">{formatUsd(fabric1YMonthly)}</p>
            </div>
            <div>
              <p className="text-100 uppercase tracking-wider text-muted-foreground">Fabric PAYG / month</p>
              <p className="mt-1 text-section-title font-semibold">{formatUsd(fabricPaygMonthly)}</p>
            </div>
            <div>
              <p className="text-100 uppercase tracking-wider text-muted-foreground">Databricks 1Y (obs.)</p>
              <p className="mt-1 text-section-title font-semibold">
                {sourceTotal1Y != null ? formatUsd(sourceTotal1Y) : "—"}
              </p>
            </div>
            <div>
              <p className="text-100 uppercase tracking-wider text-muted-foreground">Databricks PAYG (obs.)</p>
              <p className="mt-1 text-section-title font-semibold">
                {sourceTotalPayg != null ? formatUsd(sourceTotalPayg) : "—"}
              </p>
            </div>
            <div>
              <p className="text-100 uppercase tracking-wider text-muted-foreground">Databricks 3Y (obs.)</p>
              <p className="mt-1 text-section-title font-semibold">
                {sourceTotal3Y != null ? formatUsd(sourceTotal3Y) : "—"}
              </p>
            </div>
          </div>
        </Panel>
      ) : pricingIncluded === "partial" ? (
        <div className="rounded-xl border border-amber-500/60 bg-amber-500/10 p-4 text-200" role="note">
          <strong>Partial pricing coverage:</strong>{" "}
          {pricingUnmappedRuns} included run{pricingUnmappedRuns === 1 ? "" : "s"} use valid Azure
          Databricks VM SKU(s) without rates in the pricing catalog
          {pricingUnmappedSkus ? ` (${pricingUnmappedSkus})` : ""}. Fabric capacity sizing includes
          them using verified vCPU counts, while cost totals are withheld until rates are supplied.
        </div>
      ) : (
        <div className="rounded-xl border bg-card p-4 text-200 text-muted-foreground" role="note">
          Pricing is not available for this run. Supply complete pricing data to compare Fabric
          1-year/PAYG and Databricks DBU + VM compute costs.
        </div>
      )}

      <div className="grid gap-(--grid-gap) xl:grid-cols-2">
        <Panel title="Workload analyzed" subtitle={`Model v${modelVersion}`}>
          <dl className="grid gap-3 sm:grid-cols-2 text-200">
            <div><dt className="text-muted-foreground">Job runs analyzed</dt><dd className="font-semibold">{modeledCount.toLocaleString()}</dd></div>
            <div><dt className="text-muted-foreground">Invalid rows auto-excluded</dt><dd className="font-semibold">{invalidRuns.toLocaleString()}</dd></div>
            {incompleteRuns > 0 && (
              <div><dt className="text-muted-foreground">Incomplete rows ignored</dt><dd className="font-semibold">{incompleteRuns.toLocaleString()}</dd></div>
            )}
            {manuallyExcludedRuns > 0 && (
              <div><dt className="text-muted-foreground">Manually excluded (RunSettings)</dt><dd className="font-semibold">{manuallyExcludedRuns.toLocaleString()}</dd></div>
            )}
            <div><dt className="text-muted-foreground">Observed Spark CU-hours</dt><dd className="font-semibold">{observedSparkCuHours.toFixed(2)} CU-h</dd></div>
            <div><dt className="text-muted-foreground">Reported DBUs</dt><dd className="font-semibold">{reportedDBUs.toFixed(2)}</dd></div>
            <div><dt className="text-muted-foreground">Active schedule coverage</dt><dd className="font-semibold">{scheduledHours.toFixed(2)} h</dd></div>
          </dl>
        </Panel>
        <Panel title="Key demand evidence" subtitle="Observed concurrency & VM catalog resolution">
          <dl className="grid gap-3 sm:grid-cols-2 text-200">
            <div><dt className="text-muted-foreground">Peak average-allocation CUs</dt><dd className="font-semibold">{peakAverageCUs.toFixed(2)} CUs</dd></div>
            <div><dt className="text-muted-foreground">Peak max-worker envelope CUs</dt><dd className="font-semibold">{peakMaximumCUs.toFixed(2)} CUs</dd></div>
            <div><dt className="text-muted-foreground">Worst rolling 24h CU-hours</dt><dd className="font-semibold">{rolling24hCuHours.toFixed(2)} CU-h</dd></div>
            <div><dt className="text-muted-foreground">Non-burst reference SKU</dt><dd className="font-semibold">{baseFitTier}</dd></div>
            <div>
              <dt className="text-muted-foreground">VM catalog mapping</dt>
              <dd className="font-semibold">
                {vmMappingMethod === "embedded_vm_catalog"
                  ? "Embedded VM catalog + Azure Databricks fallback"
                  : "Built-in Azure Databricks VM catalog"}
              </dd>
            </div>
          </dl>
        </Panel>
      </div>

      {excludedRows.length > 0 && (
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
      )}
    </PageFrame>
  );
}

function loadCapacityScenario(storageKey: string): SavedCapacityScenario | null {
  try {
    const raw = localStorage.getItem(storageKey);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<SavedCapacityScenario>;
    if (!parsed.settings || !parsed.overrides) return null;
    return {
      settings: { ...defaultCapacitySettings, ...parsed.settings },
      overrides: parsed.overrides,
    };
  } catch {
    return null;
  }
}
