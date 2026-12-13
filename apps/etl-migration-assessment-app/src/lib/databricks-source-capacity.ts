import type { QueryRecord } from "@/hooks/use-query-records";

export interface DatabricksSourceCapacitySummary {
  status: string;
  statusDetail: string;
  recommendedTier: string;
  balancedTier: string;
  peakTier: string;
  baseFitTier: string;
  optimizedCUs: number;
  balancedCUs: number;
  peakCUs: number;
  modeledCount: number;
  excludedCount: number;
  invalidRuns: number;
  incompleteRuns: number;
  manuallyExcludedRuns: number;
  observedSparkCuHours: number;
  peakAverageCUs: number;
  peakMaximumCUs: number;
  rolling24hCuHours: number;
  reportedDBUs: number;
  scheduledHours: number;
  pricingIncluded: string;
  pricingUnmappedRuns: number;
  pricingUnmappedSkus: string;
  fabric1YMonthly: number | null;
  fabricPaygMonthly: number | null;
  sourceTotal1Y: number | null;
  sourceTotalPayg: number | null;
  sourceTotal3Y: number | null;
  vmMappingMethod: string;
  modelVersion: string;
}

export const databricksInvalidRowsCsvColumns = [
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
];

function optionalNumber(value: unknown): number | null {
  return value != null ? Number(value) : null;
}

/** Normalizes the first SourceCapacity row; empty tier strings fall back to Blocked/N/A. */
export function parseDatabricksSourceCapacity(primary: QueryRecord): DatabricksSourceCapacitySummary {
  const excludedCount = Number(primary.ExcludedCount ?? 0);
  return {
    status: String(primary.Status || "provisional"),
    statusDetail: String(primary.StatusDetail ?? ""),
    recommendedTier: String(primary.RecommendedTier || "Blocked"),
    balancedTier: String(primary.BalancedTier || "N/A"),
    peakTier: String(primary.PeakTier || "N/A"),
    baseFitTier: String(primary.BaseFitTier || "N/A"),
    optimizedCUs: Number(primary.OptimizedRequiredCUs ?? 0),
    balancedCUs: Number(primary.BalancedRequiredCUs ?? 0),
    peakCUs: Number(primary.PeakRequiredCUs ?? 0),
    modeledCount: Number(primary.ModeledCount ?? 0),
    excludedCount,
    invalidRuns: Number(primary.InvalidRuns ?? excludedCount),
    incompleteRuns: Number(primary.IncompleteRuns ?? 0),
    manuallyExcludedRuns: Number(primary.ManuallyExcludedRuns ?? 0),
    observedSparkCuHours: Number(primary.ObservedSparkCuHours ?? 0),
    peakAverageCUs: Number(primary.PeakAverageCUs ?? 0),
    peakMaximumCUs: Number(primary.PeakMaximumCUs ?? 0),
    rolling24hCuHours: Number(primary.Rolling24hCuHours ?? 0),
    reportedDBUs: Number(primary.ReportedDBUs ?? 0),
    scheduledHours: Number(primary.ScheduledHours ?? 0),
    pricingIncluded: String(primary.PricingIncluded ?? "false"),
    pricingUnmappedRuns: Number(primary.PricingUnmappedRuns ?? 0),
    pricingUnmappedSkus: String(primary.PricingUnmappedSkus ?? ""),
    fabric1YMonthly: optionalNumber(primary.Fabric1YMonthlyUsd),
    fabricPaygMonthly: optionalNumber(primary.FabricPaygMonthlyUsd),
    sourceTotal1Y: optionalNumber(primary.SourceTotal1YUsd),
    sourceTotalPayg: optionalNumber(primary.SourceTotalPaygUsd),
    sourceTotal3Y: optionalNumber(primary.SourceTotal3YUsd),
    vmMappingMethod: String(primary.VmMappingMethod ?? ""),
    modelVersion: String(primary.ModelVersion ?? "1.4.0"),
  };
}
