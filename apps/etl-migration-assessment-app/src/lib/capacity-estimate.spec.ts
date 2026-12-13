import { describe, expect, it } from "vitest";

import capacityCatalog from "@/lib/capacity-catalog.generated.json";
import {
  estimateCapacity,
  sparkBurstCu,
  type CapacitySettings,
  type CapacityWorkflow,
} from "@/lib/capacity-estimate";
import capacityVectors from "../../../../tests/fixtures/characterization/capacity-vectors.json";

interface VectorProfile {
  profile_kind?: "alteryx" | "informatica";
  counts?: Record<string, number>;
  heavy_steps?: number;
  notebook_steps?: number;
  pipeline_steps?: number;
  total_steps?: number;
  covered_by_linked_mapping?: boolean;
}

interface VectorWorkflow {
  path: string;
  recommended_target: string;
  target_components?: string[];
  profile: VectorProfile | null;
  input: Record<string, number | boolean | null> | null;
}

interface FabricCase {
  name: string;
  settings: Record<string, number | string>;
  workflows: VectorWorkflow[];
  expected: {
    monthly_cu_hours: number;
    scenarios: {
      name: string;
      required_cu: number;
      recommended_sku: string;
      payg_monthly_usd: number | null;
      one_year_ri_monthly_usd: number | null;
    }[];
    workflows: {
      workflow_path: string;
      status: string;
      model_basis: string | null;
      cu_seconds_per_run: number | null;
      monthly_cu_hours: number | null;
    }[];
  };
}

const fabricCases = (capacityVectors as unknown as { fabric_cases: FabricCase[] }).fabric_cases;
const projectionVariation = (capacityVectors as unknown as {
  default_settings: { projection_variation: number };
}).default_settings.projection_variation;
// Python CapacitySettings fields the app model exposes, and those it does not model at all.
const SHARED_SETTINGS: Record<string, keyof CapacitySettings> = {
  days_per_month: "daysPerMonth",
  peak_concurrency_percent: "peakConcurrencyPercent",
  spark_billing_mode: "sparkBillingMode",
  target_utilization: "targetUtilization",
};
const PYTHON_ONLY_PORTFOLIO_SETTINGS = new Set(["balance_weight", "capacity_floor_cu"]);

function toAppWorkflow(workflow: VectorWorkflow): CapacityWorkflow {
  const profile = workflow.profile ?? {};
  const weights =
    capacityCatalog.complexityWeights[profile.profile_kind === "informatica" ? "informatica" : "alteryx"];
  const counts = profile.counts ?? {};
  const complexityUnits = Object.entries(weights).reduce(
    (total, [key, weight]) => total + (counts[key] ?? 0) * weight,
    0,
  );
  const input = workflow.input ?? {};
  return {
    workflowPath: workflow.path,
    recommendedTarget: workflow.recommended_target,
    toolCount: 0,
    complexityScore: 0,
    refreshIntervalMinutes: (input.refresh_interval_minutes as number | undefined) ?? undefined,
    sourceRowsPerRun: (input.source_rows_per_run as number | undefined) ?? undefined,
    sparkVcores: (input.spark_vcores as number | undefined) ?? undefined,
    notebookRuntimeSeconds: (input.notebook_runtime_seconds as number | null | undefined) ?? null,
    profile: {
      profileKind: profile.profile_kind ?? "alteryx",
      targetComponents: (workflow.target_components ?? []).join(", "),
      complexityUnits,
      destCount: counts.dest ?? 0,
      heavySteps: profile.heavy_steps ?? 0,
      notebookSteps: profile.notebook_steps ?? 0,
      pipelineSteps: profile.pipeline_steps ?? 0,
      totalSteps: profile.total_steps ?? 0,
      coveredByLinkedMapping: profile.covered_by_linked_mapping ?? false,
    },
  };
}

function expectRelClose(actual: number | null | undefined, expected: number | null): void {
  if (expected === null) {
    expect(actual ?? null).toBeNull();
    return;
  }
  expect(actual).not.toBeNull();
  expect(Math.abs((actual as number) - expected)).toBeLessThanOrEqual(Math.abs(expected) * 1e-9);
}

function appSettings(fabricCase: FabricCase): Partial<CapacitySettings> {
  const settings: Partial<CapacitySettings> = {};
  for (const [key, value] of Object.entries(fabricCase.settings)) {
    const appKey = SHARED_SETTINGS[key];
    if (appKey) Object.assign(settings, { [appKey]: value });
  }
  return settings;
}

// The app model has no source-platform/target eligibility exclusions (Python excludes
// unsupported platforms, missing profiles and non-Fabric targets) and no capacity floor or
// balance weight. Portfolio scenarios are compared only where those differences cannot apply.
function portfolioCovered(fabricCase: FabricCase): boolean {
  return (
    fabricCase.expected.workflows.every((workflow) => workflow.status !== "excluded") &&
    Object.keys(fabricCase.settings).every((key) => !PYTHON_ONLY_PORTFOLIO_SETTINGS.has(key))
  );
}

describe("estimateCapacity parity with tests/fixtures/characterization/capacity-vectors.json", () => {
  it("only skips the cases that rely on Python-only exclusions or settings", () => {
    for (const fabricCase of fabricCases) {
      for (const key of Object.keys(fabricCase.settings)) {
        expect(key in SHARED_SETTINGS || PYTHON_ONLY_PORTFOLIO_SETTINGS.has(key)).toBe(true);
      }
    }
    expect(fabricCases.filter((item) => !portfolioCovered(item)).map((item) => item.name)).toEqual([
      "informatica_exclusions_missing_profile_linked_mapping_and_unsupported",
      "mixed_portfolio_spark_heavy_capacity_floor",
    ]);
  });

  it.each(fabricCases.map((item) => [item.name, item] as const))(
    "matches per-workflow CU contributions for %s",
    (_name, fabricCase) => {
      const result = estimateCapacity(
        fabricCase.workflows.map(toAppWorkflow),
        appSettings(fabricCase),
      );
      fabricCase.expected.workflows.forEach((expected, index) => {
        if (expected.status === "excluded") return;
        const actual = result.workflows[index];
        expect(actual.workflowPath).toBe(expected.workflow_path);
        expect(actual.basis).toBe(expected.model_basis);
        // The app reports projected CU-seconds; Python reports the unprojected value.
        expectRelClose(
          actual.cuSecondsPerRun,
          (expected.cu_seconds_per_run as number) * (1 + projectionVariation),
        );
        expectRelClose(actual.monthlyCuHours, expected.monthly_cu_hours);
      });
    },
  );

  it.each(fabricCases.filter(portfolioCovered).map((item) => [item.name, item] as const))(
    "matches portfolio scenarios and prices for %s",
    (_name, fabricCase) => {
      const result = estimateCapacity(
        fabricCase.workflows.map(toAppWorkflow),
        appSettings(fabricCase),
      );
      expectRelClose(result.monthlyCuHours, fabricCase.expected.monthly_cu_hours);
      result.scenarios.forEach((scenario, index) => {
        const expected = fabricCase.expected.scenarios[index];
        expect(scenario.name).toBe(expected.name);
        expectRelClose(scenario.requiredCu, expected.required_cu);
        expect(scenario.recommendedSku).toBe(expected.recommended_sku);
        expect(scenario.paygMonthlyUsd).toBe(expected.payg_monthly_usd);
        expect(scenario.oneYearRiMonthlyUsd).toBe(expected.one_year_ri_monthly_usd);
      });
    },
  );
});

describe("estimateCapacity", () => {
  it("returns ordered scenario recommendations and workflow contributions in fallback mode", () => {
    const result = estimateCapacity([
      {
        workflowPath: "simple.yxmd",
        recommendedTarget: "Dataflow Gen2",
        toolCount: 5,
        complexityScore: 9,
      },
      {
        workflowPath: "mixed.yxmd",
        recommendedTarget: "Mixed Fabric solution",
        toolCount: 32,
        complexityScore: 81,
      },
    ]);

    expect(result.workflows).toHaveLength(2);
    expect(result.monthlyCuHours).toBeGreaterThan(0);
    expect(result.scenarios.map((item) => item.name)).toEqual([
      "Optimized",
      "Balance",
      "Peak",
    ]);
    expect(result.scenarios[0].requiredCu).toBeLessThanOrEqual(result.scenarios[1].requiredCu);
    expect(result.scenarios[1].requiredCu).toBeLessThanOrEqual(result.scenarios[2].requiredCu);
    expect(result.scenarios[0].paygMonthlyUsd).not.toBeNull();
    expect(result.scenarios[0].oneYearRiMonthlyUsd).not.toBeNull();
    expect(result.pricingSource).toBe("Azure Retail List Pricing");
  });

  it("uses persisted static capacity profiles and supports autoscale Spark offloading", () => {
    const workflows = [
      {
        workflowPath: "orders.yxmd",
        recommendedTarget: "Dataflow Gen2",
        toolCount: 5,
        complexityScore: 9,
        profile: {
          profileKind: "alteryx",
          targetComponents: "Dataflow Gen2",
          complexityUnits: 2.0,
          destCount: 1,
          heavySteps: 0,
          notebookSteps: 0,
          pipelineSteps: 0,
          totalSteps: 5,
          coveredByLinkedMapping: false,
        },
      },
      {
        workflowPath: "joins.yxmd",
        recommendedTarget: "Fabric Notebook",
        toolCount: 13,
        complexityScore: 25,
        profile: {
          profileKind: "alteryx",
          targetComponents: "Fabric Notebook",
          complexityUnits: 6.5,
          destCount: 1,
          heavySteps: 2,
          notebookSteps: 1,
          pipelineSteps: 0,
          totalSteps: 13,
          coveredByLinkedMapping: false,
        },
      },
    ];

    const capacityBilled = estimateCapacity(workflows, { sparkBillingMode: "capacity" });
    const autoscaleBilled = estimateCapacity(workflows, { sparkBillingMode: "autoscale" });

    expect(capacityBilled.calibratedCount).toBe(1);
    expect(capacityBilled.heuristicCount).toBe(1);
    expect(capacityBilled.workflows[0].basis).toBe("calibrated");
    expect(capacityBilled.workflows[1].basis).toBe("heuristic");
    expect(capacityBilled.autoscaleSparkMonthlyCuHours).toBe(0);
    expect(autoscaleBilled.autoscaleSparkMonthlyCuHours).toBeGreaterThan(0);
    expect(autoscaleBilled.monthlyCuHours).toBeLessThan(capacityBilled.monthlyCuHours);
  });

  it("applies per-workflow operational overrides independently", () => {
    const baseline = estimateCapacity([
      {
        workflowPath: "daily.yxmd",
        recommendedTarget: "Dataflow Gen2",
        toolCount: 5,
        complexityScore: 9,
      },
      {
        workflowPath: "hourly.yxmd",
        recommendedTarget: "Dataflow Gen2",
        toolCount: 5,
        complexityScore: 9,
        refreshIntervalMinutes: 60,
        sourceRowsPerRun: 50_000,
        sparkVcores: 16,
      },
    ]);

    expect(baseline.workflows[0].refreshIntervalMinutes).toBe(1440);
    expect(baseline.workflows[1].refreshIntervalMinutes).toBe(60);
    expect(baseline.workflows[1].sourceRowsPerRun).toBe(50_000);
    expect(baseline.workflows[1].sparkVcores).toBe(16);
    expect(baseline.workflows[1].monthlyCuHours)
      .toBeGreaterThan(baseline.workflows[0].monthlyCuHours);
  });

  it("excludes mapping tasks covered by linked mappings and honors notebook runtime overrides", () => {
    const result = estimateCapacity([
      {
        workflowPath: "mt_orders",
        recommendedTarget: "Dataflow Gen2",
        toolCount: 4,
        complexityScore: 8,
        profile: {
          profileKind: "informatica",
          targetComponents: "Dataflow Gen2",
          complexityUnits: 3,
          destCount: 1,
          heavySteps: 1,
          notebookSteps: 0,
          pipelineSteps: 0,
          totalSteps: 4,
          coveredByLinkedMapping: true,
        },
      },
      {
        workflowPath: "nb_scoring.yxmd",
        recommendedTarget: "Fabric Notebook",
        toolCount: 6,
        complexityScore: 15,
        sparkVcores: 8,
        notebookRuntimeSeconds: 300,
        profile: {
          profileKind: "alteryx",
          targetComponents: "Fabric Notebook",
          complexityUnits: 4,
          destCount: 1,
          heavySteps: 0,
          notebookSteps: 2,
          pipelineSteps: 0,
          totalSteps: 6,
          coveredByLinkedMapping: false,
        },
      },
    ]);

    expect(result.excludedCount).toBe(1);
    expect(result.calibratedCount).toBe(0);
    expect(result.heuristicCount).toBe(1);
    expect(result.workflows[0].excluded).toBe(true);
    expect(result.workflows[0].cuSecondsPerRun).toBe(0);
    expect(result.workflows[0].monthlyCuHours).toBe(0);
    expect(result.workflows[1].excluded).toBe(false);
    expect(result.workflows[1].effectiveNotebookRuntimeSeconds).toBe(300);
    // 8 vCores = 4 Spark CU * 300s = 1200 notebook CU-s/run
    expect(result.workflows[1].notebookCuSecondsPerRun).toBe(1200);
  });

  it("scales multi-workflow portfolios smoothly using 24h smoothing and Fabric burst ceilings", () => {
    const workflowCount = 120;
    const sparkCount = 30;
    const workflows = Array.from({ length: workflowCount }, (_, idx) => ({
      workflowPath: `wf_${idx}.yxmd`,
      recommendedTarget: idx < sparkCount ? "Fabric Notebook" : "Dataflow Gen2",
      toolCount: 12,
      complexityScore: 18,
      profile: {
        profileKind: "alteryx",
        targetComponents: idx < sparkCount ? "Fabric Notebook" : "Dataflow Gen2",
        complexityUnits: idx < sparkCount ? 18.06 : 8.75,
        destCount: idx < sparkCount ? 0 : 1,
        heavySteps: 0,
        notebookSteps: idx < sparkCount ? 1 : 0,
        pipelineSteps: 0,
        totalSteps: 12,
        coveredByLinkedMapping: false,
      },
    }));

    const base = estimateCapacity(workflows);
    expect(base.scenarios[0].requiredCu).toBeLessThanOrEqual(base.scenarios[1].requiredCu);
    expect(base.scenarios[1].requiredCu).toBeLessThanOrEqual(base.scenarios[2].requiredCu);
    expect(base.scenarios.map((s) => s.recommendedSku)).toEqual(["F8", "F32", "F64"]);

    const higherOverlap = estimateCapacity(workflows, { peakConcurrencyPercent: 50 });
    expect(higherOverlap.scenarios[2].requiredCu).toBeGreaterThan(base.scenarios[2].requiredCu);

    const autoscale = estimateCapacity(workflows, { sparkBillingMode: "autoscale" });
    expect(autoscale.scenarios[1].requiredCu).toBeLessThan(base.scenarios[1].requiredCu);
    expect(autoscale.scenarios[2].requiredCu).toBeLessThan(base.scenarios[2].requiredCu);
  });

  it("enforces Spark burst vCore ceilings for large single notebooks", () => {
    const result = estimateCapacity([
      {
        workflowPath: "heavy_spark.yxmd",
        recommendedTarget: "Fabric Notebook",
        toolCount: 4,
        complexityScore: 10,
        sparkVcores: 64,
        notebookRuntimeSeconds: 60,
        profile: {
          profileKind: "alteryx",
          targetComponents: "Fabric Notebook",
          complexityUnits: 1.06,
          destCount: 0,
          heavySteps: 0,
          notebookSteps: 1,
          pipelineSteps: 0,
          totalSteps: 1,
          coveredByLinkedMapping: false,
        },
      },
    ]);

    expect(result.scenarios[0].recommendedSku).toBe("F16");
    expect(result.scenarios[0].requiredCu).toBeCloseTo(64 / 6, 5);
  });

  it("derives the Spark burst divisor from the catalog tier table (ADR-003)", () => {
    for (let vcores = 0.5; vcores <= 1200; vcores += 0.5) {
      expect(sparkBurstCu(vcores)).toBe(vcores <= 20 ? vcores / 10 : vcores / 6);
    }
    expect(sparkBurstCu(0)).toBe(0);
    expect(sparkBurstCu(60000)).toBe(10000);
    expect(capacityCatalog.overflowLabel).toBe("Multiple capacities (>F8192)");
  });

  it("returns No demand when portfolio and interactive users are both empty", () => {
    const result = estimateCapacity([], { interactiveUsers: 0 });
    expect(result.scenarios.map((s) => s.recommendedSku)).toEqual([
      "No demand",
      "No demand",
      "No demand",
    ]);
    expect(result.scenarios.every((s) => s.requiredCu === 0)).toBe(true);
  });
});
