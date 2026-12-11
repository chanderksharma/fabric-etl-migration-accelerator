import type { ColumnMetadataMap } from "@/lib/to-data-table";
import query from "./source-capacity-excluded.dax?raw";

export const connection = "assessmentmodel";

export const scopeByBusinessFilters = false;

export const rowLimit = 250;

export { query };

export const columnMetadata: ColumnMetadataMap = {
  "SourceCapacityExcluded[SourcePath]": { name: "SourcePath", displayName: "Workbook" },
  "SourceCapacityExcluded[SourceRow]": { name: "SourceRow", displayName: "Source row", format: "#,##0" },
  "SourceCapacityExcluded[AssetName]": { name: "AssetName", displayName: "job_name" },
  "SourceCapacityExcluded[Status]": { name: "Status", displayName: "Status" },
  "SourceCapacityExcluded[Reason]": { name: "Reason", displayName: "Reason / action" },
  "SourceCapacityExcluded[StartTime]": { name: "StartTime", displayName: "start_time" },
  "SourceCapacityExcluded[EndTime]": { name: "EndTime", displayName: "end_time" },
  "SourceCapacityExcluded[DriverNodeType]": { name: "DriverNodeType", displayName: "driver_node_type" },
  "SourceCapacityExcluded[MaxWorkers]": { name: "MaxWorkers", displayName: "max_workers" },
  "SourceCapacityExcluded[AvgWorkers]": { name: "AvgWorkers", displayName: "avg_workers" },
  "SourceCapacityExcluded[DBUs]": { name: "DBUs", displayName: "dbus" },
  "SourceCapacityExcluded[CostUsd]": { name: "CostUsd", displayName: "cost_usd" },
  "[RowCount]": { name: "RowCount", displayName: "Rows", format: "#,##0" },
};
