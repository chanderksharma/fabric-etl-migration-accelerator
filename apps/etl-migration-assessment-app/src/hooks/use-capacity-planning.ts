import { useMemo, useState } from "react";

import { useQueryRecords } from "@/hooks/use-query-records";
import {
  defaultCapacitySettings,
  estimateCapacity,
  type CapacitySettings,
} from "@/lib/capacity-estimate";
import {
  applyCapacityOverride,
  capacityEstimateCsvColumns,
  capacityScenarioStorageKey,
  loadCapacityScenario,
  toCapacityEstimateRows,
  toCapacityProfileMap,
  toCapacityWorkflows,
  type CapacityOverride,
  type CapacityOverrides,
} from "@/lib/capacity-planning";
import { downloadCsv, downloadJson } from "@/lib/download";
import { workflows } from "@/queries";

export function useCapacityPlanning(runId: string) {
  const workflowQuery = useQueryRecords(workflows.register);
  const profileQuery = useQueryRecords(workflows.capacityProfiles);
  const sourceCapacityQuery = useQueryRecords(workflows.sourceCapacity);
  const sourceExcludedQuery = useQueryRecords(workflows.sourceCapacityExcluded);
  const storageKey = capacityScenarioStorageKey(runId);
  const [saved] = useState(() => loadCapacityScenario(storageKey));
  const [settings, setSettings] = useState<CapacitySettings>(
    saved?.settings ?? defaultCapacitySettings,
  );
  const [overrides, setOverrides] = useState<CapacityOverrides>(saved?.overrides ?? {});
  const [savedNotice, setSavedNotice] = useState("");

  const profileByKey = useMemo(
    () => toCapacityProfileMap(profileQuery.records),
    [profileQuery.records],
  );

  const estimate = useMemo(
    () => estimateCapacity(toCapacityWorkflows(workflowQuery.records, profileByKey, overrides), settings),
    [overrides, profileByKey, settings, workflowQuery.records],
  );

  const rows = useMemo(() => toCapacityEstimateRows(estimate), [estimate]);

  const hasDatabricksWorkflows = workflowQuery.records.some(
    (record) => String(record.SourcePlatform ?? "").toLowerCase() === "databricks",
  );

  const updateOverride = (workflowPath: string, patch: Partial<CapacityOverride>) => {
    setOverrides((current) => applyCapacityOverride(current, workflowPath, patch, settings));
    setSavedNotice("");
  };

  const exportCsv = () => downloadCsv("capacity-estimate.csv", capacityEstimateCsvColumns, rows);

  const exportJson = () =>
    downloadJson("capacity-estimate.json", { runId, settings, overrides, estimate });

  const resetAssumptions = () => {
    setSettings(defaultCapacitySettings);
    setOverrides({});
    localStorage.removeItem(storageKey);
    setSavedNotice("Capacity assumptions reset to model defaults.");
  };

  const saveAssumptions = () => {
    localStorage.setItem(storageKey, JSON.stringify({ settings, overrides }));
    setSavedNotice("Capacity assumptions saved in this browser for the selected run.");
  };

  return {
    workflowQuery,
    sourceCapacityQuery,
    sourceExcludedQuery,
    settings,
    setSettings,
    savedNotice,
    estimate,
    rows,
    hasStaticProfiles: profileByKey.size > 0,
    hasDatabricksWorkflows,
    updateOverride,
    exportCsv,
    exportJson,
    resetAssumptions,
    saveAssumptions,
  };
}
