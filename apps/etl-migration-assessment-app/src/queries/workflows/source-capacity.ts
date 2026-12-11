import type { ColumnMetadataMap } from "@/lib/to-data-table";
import query from "./source-capacity.dax?raw";

export const connection = "assessmentmodel";

export const scopeByBusinessFilters = false;

export { query };

export const columnMetadata: ColumnMetadataMap = {
  "SourceCapacity[SourcePath]": { name: "SourcePath", displayName: "Workbook" },
  "SourceCapacity[PlatformId]": { name: "PlatformId", displayName: "Platform" },
  "SourceCapacity[ModelVersion]": { name: "ModelVersion", displayName: "Model version" },
  "SourceCapacity[Status]": { name: "Status", displayName: "Status" },
  "SourceCapacity[StatusDetail]": { name: "StatusDetail", displayName: "Status detail" },
  "SourceCapacity[ConfidenceWarning]": { name: "ConfidenceWarning", displayName: "Confidence warning" },
  "SourceCapacity[RecommendedTier]": { name: "RecommendedTier", displayName: "Smoothed Min SKU" },
  "SourceCapacity[BalancedTier]": { name: "BalancedTier", displayName: "Balanced SKU" },
  "SourceCapacity[PeakTier]": { name: "PeakTier", displayName: "Peak SKU" },
  "SourceCapacity[BaseFitTier]": { name: "BaseFitTier", displayName: "Base-fit SKU" },
  "SourceCapacity[PricingIncluded]": { name: "PricingIncluded", displayName: "Pricing included" },
  "SourceCapacity[PricingUnmappedSkus]": { name: "PricingUnmappedSkus", displayName: "Unpriced VM SKUs" },
  "SourceCapacity[VmMappingMethod]": { name: "VmMappingMethod", displayName: "VM catalog" },
  "[AssetCount]": { name: "AssetCount", displayName: "Active runs", format: "#,##0" },
  "[ModeledCount]": { name: "ModeledCount", displayName: "Included runs", format: "#,##0" },
  "[ExcludedCount]": { name: "ExcludedCount", displayName: "Excluded runs", format: "#,##0" },
  "[InvalidRuns]": { name: "InvalidRuns", displayName: "Invalid runs", format: "#,##0" },
  "[IncompleteRuns]": { name: "IncompleteRuns", displayName: "Incomplete runs", format: "#,##0" },
  "[ManuallyExcludedRuns]": { name: "ManuallyExcludedRuns", displayName: "Manually excluded", format: "#,##0" },
  "[OptimizedRequiredCUs]": { name: "OptimizedRequiredCUs", displayName: "Smoothed Min CUs", format: "#,##0.00" },
  "[BalancedRequiredCUs]": { name: "BalancedRequiredCUs", displayName: "Balanced CUs", format: "#,##0.00" },
  "[PeakRequiredCUs]": { name: "PeakRequiredCUs", displayName: "Peak CUs", format: "#,##0.00" },
  "[ObservedSparkCuHours]": { name: "ObservedSparkCuHours", displayName: "Observed Spark CU-h", format: "#,##0.00" },
  "[PeakAverageCUs]": { name: "PeakAverageCUs", displayName: "Peak average CUs", format: "#,##0.00" },
  "[PeakMaximumCUs]": { name: "PeakMaximumCUs", displayName: "Peak max CUs", format: "#,##0.00" },
  "[Rolling24hCuHours]": { name: "Rolling24hCuHours", displayName: "Worst 24h CU-h", format: "#,##0.00" },
  "[ReportedDBUs]": { name: "ReportedDBUs", displayName: "Reported DBUs", format: "#,##0.00" },
  "[ScheduledHours]": { name: "ScheduledHours", displayName: "Scheduled hours", format: "#,##0.00" },
  "[PricingUnmappedRuns]": { name: "PricingUnmappedRuns", displayName: "Unpriced valid runs", format: "#,##0" },
  "[FabricPaygMonthlyUsd]": { name: "FabricPaygMonthlyUsd", displayName: "Fabric PAYG / month", format: "$#,##0.00" },
  "[Fabric1YMonthlyUsd]": { name: "Fabric1YMonthlyUsd", displayName: "Fabric 1Y RI / month", format: "$#,##0.00" },
  "[SourceTotalPaygUsd]": { name: "SourceTotalPaygUsd", displayName: "Databricks PAYG (obs.)", format: "$#,##0.00" },
  "[SourceTotal1YUsd]": { name: "SourceTotal1YUsd", displayName: "Databricks 1Y (obs.)", format: "$#,##0.00" },
  "[SourceTotal3YUsd]": { name: "SourceTotal3YUsd", displayName: "Databricks 3Y (obs.)", format: "$#,##0.00" },
};
