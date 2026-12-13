import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { defaultCapacitySettings } from "@/lib/capacity-estimate";
import {
  applyCapacityOverride,
  capacityScenarioLabel,
  componentBreakdown,
  loadCapacityScenario,
  toCapacityProfileMap,
  toCapacityWorkflows,
} from "@/lib/capacity-planning";

function memoryStorage(): Pick<Storage, "getItem" | "setItem"> {
  const values = new Map<string, string>();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => void values.set(key, value),
  };
}

describe("capacity planning helpers", () => {
  // The Node test runtime may not expose a usable Web Storage implementation.
  beforeEach(() => {
    vi.stubGlobal("localStorage", memoryStorage());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("labels scenarios with their user-facing names", () => {
    expect(capacityScenarioLabel("Optimized")).toBe("Smoothed Minimum");
    expect(capacityScenarioLabel("Balance")).toBe("Balanced");
    expect(capacityScenarioLabel("Peak")).toBe("Peak");
  });

  it("summarizes only non-zero component CU-seconds and flags Autoscale notebooks", () => {
    const item = { dataflowCuSecondsPerRun: 120.4, notebookCuSecondsPerRun: 30.6, pipelineCuSecondsPerRun: 0 };
    expect(componentBreakdown(item, "capacity")).toBe("DF 120 · NB 31");
    expect(componentBreakdown(item, "autoscale")).toBe("DF 120 · NB 31 (Autoscale)");
    expect(componentBreakdown({ dataflowCuSecondsPerRun: 0, notebookCuSecondsPerRun: 0, pipelineCuSecondsPerRun: 0 }, "capacity")).toBe("");
  });

  it("maps capacity profiles by workflow key and joins them with per-workflow overrides", () => {
    const profiles = toCapacityProfileMap([
      { WorkflowKey: "wf-1", TargetComponents: "Dataflow Gen2", ComplexityUnits: 14, DestCount: 2, CoveredByLinkedMapping: 0 },
    ]);
    expect(profiles.get("wf-1")).toMatchObject({
      profileKind: "alteryx",
      targetComponents: "Dataflow Gen2",
      complexityUnits: 14,
      destCount: 2,
      heavySteps: 0,
      coveredByLinkedMapping: false,
    });

    const workflows = toCapacityWorkflows(
      [{ WorkflowKey: "wf-1", WorkflowPath: "orders.yxmd", RecommendedTarget: "Dataflow Gen2", ToolCount: 5, ComplexityScore: 12 }],
      profiles,
      { "orders.yxmd": { refreshIntervalMinutes: 60, sourceRowsPerRun: 5000, sparkVcores: 16 } },
    );
    expect(workflows).toEqual([
      expect.objectContaining({
        workflowPath: "orders.yxmd",
        toolCount: 5,
        complexityScore: 12,
        profile: profiles.get("wf-1"),
        refreshIntervalMinutes: 60,
        sourceRowsPerRun: 5000,
        sparkVcores: 16,
      }),
    ]);
  });

  it("seeds a new override from global settings and preserves earlier override fields", () => {
    const settings = { ...defaultCapacitySettings, refreshIntervalMinutes: 720, sparkVcores: 16 };
    const first = applyCapacityOverride({}, "orders.yxmd", { sourceRowsPerRun: 50_000 }, settings);
    expect(first["orders.yxmd"]).toEqual({
      refreshIntervalMinutes: 720,
      sourceRowsPerRun: 50_000,
      sparkVcores: 16,
      notebookRuntimeSeconds: null,
    });

    const second = applyCapacityOverride(first, "orders.yxmd", { notebookRuntimeSeconds: 90 }, defaultCapacitySettings);
    expect(second["orders.yxmd"]).toEqual({
      refreshIntervalMinutes: 720,
      sourceRowsPerRun: 50_000,
      sparkVcores: 16,
      notebookRuntimeSeconds: 90,
    });
  });

  it("loads saved scenarios merged with defaults and rejects incomplete or corrupt entries", () => {
    localStorage.setItem("saved", JSON.stringify({ settings: { sparkVcores: 32 }, overrides: {} }));
    localStorage.setItem("partial", JSON.stringify({ settings: { sparkVcores: 32 } }));
    localStorage.setItem("corrupt", "{not json");

    expect(loadCapacityScenario("saved")).toEqual({
      settings: { ...defaultCapacitySettings, sparkVcores: 32 },
      overrides: {},
    });
    expect(loadCapacityScenario("partial")).toBeNull();
    expect(loadCapacityScenario("corrupt")).toBeNull();
    expect(loadCapacityScenario("missing")).toBeNull();
  });
});
