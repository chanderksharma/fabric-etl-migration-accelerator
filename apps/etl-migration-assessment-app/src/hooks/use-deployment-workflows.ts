import { useMemo } from "react";

import { useSemanticModelQuery } from "@/hooks/use-semantic-model-query";
import { parseTargetComponents, type WorkflowOption } from "@/lib/deployment-targets";
import { toDataTable } from "@/lib/to-data-table";
import { workflows } from "@/queries";

/** Loads dispatchable workflows from the register, enriched with capacity-profile target components. */
export function useDeploymentWorkflows(preselectedWorkflowPath?: string) {
  const { data, isLoading, error } = useSemanticModelQuery(workflows.register);
  const { data: profileData } = useSemanticModelQuery(workflows.capacityProfiles);

  const componentsByKey = useMemo(() => {
    const map = new Map<string, string[]>();
    if (profileData?.status !== "success") return map;
    const table = toDataTable(profileData.table, workflows.capacityProfiles.columnMetadata);
    const indexes = Object.fromEntries(table.columns.map((column, index) => [column.name, index]));
    if (indexes.WorkflowKey === undefined || indexes.TargetComponents === undefined) return map;
    for (const row of table.rows) {
      const key = String(row[indexes.WorkflowKey] ?? "");
      const raw = String(row[indexes.TargetComponents] ?? "");
      if (!key || !raw) continue;
      map.set(key, parseTargetComponents(raw));
    }
    return map;
  }, [profileData]);

  const allWorkflows = useMemo(() => {
    if (data?.status !== "success") return [];
    const table = toDataTable(data.table, workflows.register.columnMetadata);
    const indexes = Object.fromEntries(table.columns.map((column, index) => [column.name, index]));
    return table.rows
      .map((row): WorkflowOption => {
        const workflowKey = String(row[indexes.WorkflowKey] ?? "");
        return {
          workflowKey,
          workflowPath: String(row[indexes.WorkflowPath] ?? ""),
          sourcePlatform: String(row[indexes.SourcePlatform] ?? ""),
          nativeId: String(row[indexes.NativeId] ?? ""),
          recommendedTarget: String(row[indexes.RecommendedTarget] ?? ""),
          targetComponents: componentsByKey.get(workflowKey) ?? [],
          migrationWave: String(row[indexes.MigrationWave] ?? ""),
          complexityScore: Number(row[indexes.ComplexityScore] ?? 0),
        };
      })
      .filter((workflow) => workflow.workflowPath);
  }, [componentsByKey, data]);

  const workflowOptions = useMemo(
    () => allWorkflows.filter((workflow) => workflow.recommendedTarget !== "Manual rework"),
    [allWorkflows],
  );

  const preselectionNotice = useMemo(() => {
    if (!preselectedWorkflowPath) return "";
    const matched = allWorkflows.find((item) => item.workflowPath === preselectedWorkflowPath);
    if (matched && matched.recommendedTarget === "Manual rework") {
      return `${preselectedWorkflowPath} requires manual rework and is not dispatchable.`;
    }
    return "";
  }, [allWorkflows, preselectedWorkflowPath]);

  return {
    workflowOptions,
    preselectionNotice,
    isLoading,
    hasData: Boolean(data),
    error,
  };
}
