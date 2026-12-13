import type { QueryRecord } from "@/hooks/use-query-records";
import {
  defaultCapacitySettings,
  type CapacityEstimate,
  type CapacityProfileMetrics,
  type CapacityScenario,
  type CapacitySettings,
  type CapacityWorkflow,
  type SparkBillingMode,
} from "@/lib/capacity-estimate";

export interface CapacityOverride {
  refreshIntervalMinutes: number;
  sourceRowsPerRun: number;
  sparkVcores: number;
  notebookRuntimeSeconds?: number | null;
}

export type CapacityOverrides = Record<string, CapacityOverride>;

export interface SavedCapacityScenario {
  settings: CapacitySettings;
  overrides: CapacityOverrides;
}

export const sparkVcoreOptions = [4, 8, 16, 32, 64] as const;

export const capacityEstimateCsvColumns = [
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
];

const usdFormatter = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
});

export function formatUsd(value: number): string {
  return usdFormatter.format(value);
}

export function capacityScenarioLabel(name: CapacityScenario["name"]): string {
  if (name === "Optimized") return "Smoothed Minimum";
  if (name === "Balance") return "Balanced";
  return "Peak";
}

export function componentBreakdown(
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

export function toCapacityProfileMap(records: QueryRecord[]): Map<unknown, CapacityProfileMetrics> {
  const map = new Map<unknown, CapacityProfileMetrics>();
  for (const record of records) {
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
}

export function toCapacityWorkflows(
  records: QueryRecord[],
  profileByKey: Map<unknown, CapacityProfileMetrics>,
  overrides: CapacityOverrides,
): CapacityWorkflow[] {
  return records.map((record) => ({
    workflowPath: String(record.WorkflowPath ?? ""),
    recommendedTarget: String(record.RecommendedTarget ?? ""),
    toolCount: Number(record.ToolCount ?? 0),
    complexityScore: Number(record.ComplexityScore ?? 0),
    profile: profileByKey.get(record.WorkflowKey),
    ...overrides[String(record.WorkflowPath ?? "")],
  }));
}

export function toCapacityEstimateRows(estimate: CapacityEstimate) {
  return estimate.workflows.map((item) => ({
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
}

/** Applies a per-workflow patch, seeding untouched fields from the existing override or global settings. */
export function applyCapacityOverride(
  current: CapacityOverrides,
  workflowPath: string,
  patch: Partial<CapacityOverride>,
  settings: CapacitySettings,
): CapacityOverrides {
  return {
    ...current,
    [workflowPath]: {
      refreshIntervalMinutes:
        current[workflowPath]?.refreshIntervalMinutes ?? settings.refreshIntervalMinutes,
      sourceRowsPerRun: current[workflowPath]?.sourceRowsPerRun ?? settings.sourceRowsPerRun,
      sparkVcores: current[workflowPath]?.sparkVcores ?? settings.sparkVcores,
      notebookRuntimeSeconds: current[workflowPath]?.notebookRuntimeSeconds ?? null,
      ...patch,
    },
  };
}

export function capacityScenarioStorageKey(runId: string): string {
  return `etl-capacity-scenario:${runId}`;
}

export function loadCapacityScenario(storageKey: string): SavedCapacityScenario | null {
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
