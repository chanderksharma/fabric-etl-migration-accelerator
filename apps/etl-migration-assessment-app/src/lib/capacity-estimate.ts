import capacityCatalog from "./capacity-catalog.generated.json";

export type SparkBillingMode = "capacity" | "autoscale";

export interface CapacityProfileMetrics {
  profileKind: string;
  targetComponents: string;
  complexityUnits: number;
  destCount: number;
  heavySteps: number;
  notebookSteps: number;
  pipelineSteps: number;
  totalSteps: number;
  coveredByLinkedMapping: boolean;
}

export interface CapacityWorkflow {
  workflowPath: string;
  recommendedTarget: string;
  toolCount: number;
  complexityScore: number;
  profile?: CapacityProfileMetrics;
  refreshIntervalMinutes?: number;
  sourceRowsPerRun?: number;
  sparkVcores?: number;
  notebookRuntimeSeconds?: number | null;
}

export interface CapacitySettings {
  refreshIntervalMinutes: number;
  sourceRowsPerRun: number;
  sparkVcores: number;
  daysPerMonth: number;
  targetUtilization: number;
  burstWindowMinutes: number;
  peakConcurrencyPercent: number;
  sparkBillingMode: SparkBillingMode;
  interactiveUsers: number;
}

export const defaultCapacitySettings: CapacitySettings = {
  refreshIntervalMinutes: 1440,
  sourceRowsPerRun: 1000,
  sparkVcores: 8,
  daysPerMonth: 31,
  targetUtilization: 0.8,
  burstWindowMinutes: 5,
  peakConcurrencyPercent: 25,
  sparkBillingMode: "capacity",
  interactiveUsers: 1,
};

export interface CapacityWorkflowEstimate extends CapacityWorkflow {
  basis: "calibrated" | "heuristic" | "normalized heuristic" | "excluded";
  targetComponents: string[];
  excluded: boolean;
  exclusionReason?: string;
  effectiveNotebookRuntimeSeconds: number | null;
  dataflowCuRate?: number;
  dataflowCuSecondsPerRun: number;
  notebookCuSecondsPerRun: number;
  pipelineCuSecondsPerRun: number;
  cuSecondsPerRun: number;
  monthlyCuHours: number;
  autoscaleSparkMonthlyCuHours: number;
}

export interface CapacityScenario {
  name: "Optimized" | "Balance" | "Peak";
  requiredCu: number;
  recommendedSku: string;
  paygMonthlyUsd: number | null;
  oneYearRiMonthlyUsd: number | null;
}

export interface CapacityEstimate {
  monthlyCuHours: number;
  autoscaleSparkMonthlyCuHours: number;
  calibratedCount: number;
  heuristicCount: number;
  excludedCount: number;
  pricingSource: string;
  pricingRegion: string;
  pricingBasis: string;
  pricingCurrency: string;
  scenarios: CapacityScenario[];
  workflows: CapacityWorkflowEstimate[];
}

// SKU ladder, burst parameters and reference prices come from capacity-catalog.generated.json,
// generated from the Python Fabric SKU catalog by scripts/generate-capacity-catalog.mjs.
const skuTiers: readonly number[] = capacityCatalog.skuTiers;
const fabricComponents = new Set(["Dataflow Gen2", "Fabric Notebook", "Fabric Pipeline"]);
// Public West Europe Azure Retail list monthly Fabric capacity prices (PAYG, 1Y RI) for F2-F2048.
const azureRetailCapacityPrices: Record<string, [number, number]> = Object.fromEntries(
  Object.entries(capacityCatalog.referencePrices.monthlyUsdBySku).map(([sku, [payg, oneYearRi]]) => [
    sku,
    [payg, oneYearRi],
  ]),
);
const sparkBurst = capacityCatalog.sparkBurst;
const dataflowBurst = capacityCatalog.dataflowBurst;

// Constants synchronized with packages/etl-target-fabric/src/etl_target_fabric/capacity/model.py (CAPACITY_MODEL_VERSION = "3.4.0").
const MODEL = {
  secondsPerComplexityElement: 5.231236918751955,
  minimumSecondsPerOutput: 39.18196452145214,
  initialCuRate: 12,
  subsequentCuRate: 1.5,
  cuRateThresholdSeconds: 600,
  extraOutputOverlap: 0,
  projectionVariation: 0.01,
  secondsPerHeavyStepPerThousandRows: 1.255806863185154,
  secondsPerHundredRows: 0.000189,
  calibrationMultiplier: 1,
  pipelineOrchestrationCuSecondsPerActivity: 20,
  pipelineCopyBaseSeconds: 15,
  pipelineCopyCuPerSecond: 1.5,
  activeUsersPerDay: 1,
  averageActiveHoursPerUser: 2,
  peakConcurrentUsers: 1,
  cuPerActiveUser: 0.3,
  interactivePeakFactor: 2,
  balanceWeight: 0.5,
};

export function estimateCapacity(
  workflows: CapacityWorkflow[],
  settingsInput: Partial<CapacitySettings> = {},
): CapacityEstimate {
  const settings: CapacitySettings = {
    ...defaultCapacitySettings,
    ...settingsInput,
    refreshIntervalMinutes: clampPositive(
      settingsInput.refreshIntervalMinutes ?? defaultCapacitySettings.refreshIntervalMinutes,
      1440,
      1,
      1440,
    ),
    sourceRowsPerRun: clampPositive(
      settingsInput.sourceRowsPerRun ?? defaultCapacitySettings.sourceRowsPerRun,
      1000,
      1,
      100_000_000,
    ),
    sparkVcores: clampPositive(
      settingsInput.sparkVcores ?? defaultCapacitySettings.sparkVcores,
      8,
      2,
      512,
    ),
    daysPerMonth: clampPositive(
      settingsInput.daysPerMonth ?? defaultCapacitySettings.daysPerMonth,
      31,
      1,
      366,
    ),
    targetUtilization: clampPositive(
      settingsInput.targetUtilization ?? defaultCapacitySettings.targetUtilization,
      0.8,
      0.1,
      1,
    ),
    burstWindowMinutes: clampPositive(
      settingsInput.burstWindowMinutes ?? defaultCapacitySettings.burstWindowMinutes,
      5,
      1,
      1440,
    ),
    peakConcurrencyPercent: clampPositive(
      settingsInput.peakConcurrencyPercent ?? defaultCapacitySettings.peakConcurrencyPercent,
      25,
      5,
      100,
    ),
    interactiveUsers: clampPositive(
      settingsInput.interactiveUsers ?? defaultCapacitySettings.interactiveUsers,
      1,
      0,
      10_000,
    ),
  };

  const estimates = workflows.map((workflow) => estimateWorkflow(workflow, settings));
  const modeled = estimates.filter((item) => !item.excluded);
  const dailyCuSeconds = modeled.reduce(
    (total, item) =>
      total + item.cuSecondsPerRun * 1440 / (item.refreshIntervalMinutes ?? settings.refreshIntervalMinutes),
    0,
  );
  const monthlyCuHours = modeled.reduce((total, item) => total + item.monthlyCuHours, 0);
  const autoscaleSparkMonthlyCuHours = modeled.reduce(
    (total, item) => total + item.autoscaleSparkMonthlyCuHours,
    0,
  );
  const capacitySparkVcores = modeled
    .filter(
      (item) =>
        settings.sparkBillingMode === "capacity" &&
        item.targetComponents.includes("Fabric Notebook"),
    )
    .map((item) => item.sparkVcores ?? settings.sparkVcores)
    .sort((a, b) => b - a);
  const dataflowCuRates = modeled
    .filter(
      (item) =>
        item.targetComponents.includes("Dataflow Gen2") &&
        (item.dataflowCuRate ?? 0) > 0,
    )
    .map((item) => item.dataflowCuRate ?? 0)
    .sort((a, b) => b - a);

  const backgroundCu = dailyCuSeconds / 86_400;
  const interactiveAverage =
    settings.interactiveUsers *
    MODEL.averageActiveHoursPerUser *
    3600 *
    MODEL.cuPerActiveUser /
    86_400;
  const interactivePeak =
    settings.interactiveUsers * MODEL.cuPerActiveUser * MODEL.interactivePeakFactor;
  const averageNeed = (backgroundCu + interactiveAverage) / settings.targetUtilization;
  const steadyOptimized = Math.max(
    averageNeed,
    (backgroundCu + interactivePeak) / settings.targetUtilization,
  );

  const sparkCount = capacitySparkVcores.length;
  const dataflowCount = dataflowCuRates.length;
  const peakRatio = settings.peakConcurrencyPercent / 100;
  const weight = MODEL.balanceWeight;

  const sparkOptWave = sparkCount
    ? Math.min(sparkCount, Math.max(1, Math.ceil(sparkCount / 24)))
    : 0;
  const sparkPeakWave = sparkCount
    ? Math.min(sparkCount, Math.max(sparkOptWave, Math.ceil(sparkCount * peakRatio)))
    : 0;
  const sparkBalanceWave = sparkCount
    ? Math.min(
        sparkPeakWave,
        Math.max(sparkOptWave, Math.ceil(sparkOptWave ** (1 - weight) * sparkPeakWave ** weight)),
      )
    : 0;

  const dfOptWave = dataflowCount
    ? Math.min(dataflowCount, Math.max(1, Math.ceil(dataflowCount / 24)))
    : 0;
  const dfPeakWave = dataflowCount
    ? Math.min(dataflowCount, Math.max(dfOptWave, Math.ceil(dataflowCount * peakRatio)))
    : 0;
  const dfBalanceWave = dataflowCount
    ? Math.min(
        dfPeakWave,
        Math.max(dfOptWave, Math.ceil(dfOptWave ** (1 - weight) * dfPeakWave ** weight)),
      )
    : 0;

  const sparkOptimizedCu = sparkCount
    ? sparkBurstCu(
        capacitySparkVcores.slice(0, sparkOptWave).reduce((total, value) => total + value, 0),
      )
    : 0;
  const dfOptimizedCu = dataflowBurstCu(dataflowCuRates, dfOptWave);
  const optimized = Math.max(
    steadyOptimized,
    dataflowCount ? (dfOptimizedCu + interactivePeak) / settings.targetUtilization : 0,
    sparkOptimizedCu,
    dfOptimizedCu + sparkOptimizedCu,
  );

  const peakSurge = 1.5 + 2.0 * peakRatio;
  const steadyPeak =
    (backgroundCu * peakSurge + interactivePeak * 1.5) / settings.targetUtilization;
  const sparkPeakCu = sparkCount
    ? sparkBurstCu(
        capacitySparkVcores.slice(0, sparkPeakWave).reduce((total, value) => total + value, 0),
      )
    : 0;
  const dfPeakCu = dataflowBurstCu(dataflowCuRates, dfPeakWave);
  const peak = Math.max(
    optimized,
    steadyPeak,
    dataflowCount ? (dfPeakCu + interactivePeak * 1.5) / settings.targetUtilization : 0,
    sparkPeakCu,
    dfPeakCu + sparkPeakCu,
  );

  const balanceSurge = 1.0 + (peakSurge - 1.0) * weight;
  const balanceInteractiveFactor = 1.0 + 0.5 * weight;
  const steadyBalance =
    (backgroundCu * balanceSurge + interactivePeak * balanceInteractiveFactor) /
    settings.targetUtilization;
  const sparkBalanceCu = sparkCount
    ? sparkBurstCu(
        capacitySparkVcores.slice(0, sparkBalanceWave).reduce((total, value) => total + value, 0),
      )
    : 0;
  const dfBalanceCu = dataflowBurstCu(dataflowCuRates, dfBalanceWave);
  const geometricMidpoint =
    optimized > 0 && peak > 0
      ? optimized ** (1 - weight) * peak ** weight
      : optimized + (peak - optimized) * weight;
  const balance = Math.min(
    peak,
    Math.max(
      optimized,
      steadyBalance,
      dataflowCount
        ? (dfBalanceCu + interactivePeak * balanceInteractiveFactor) / settings.targetUtilization
        : 0,
      sparkBalanceCu,
      dfBalanceCu + sparkBalanceCu,
      geometricMidpoint,
    ),
  );

  return {
    monthlyCuHours,
    autoscaleSparkMonthlyCuHours,
    calibratedCount: modeled.filter((item) => item.basis === "calibrated").length,
    heuristicCount: modeled.filter((item) => item.basis !== "calibrated").length,
    excludedCount: estimates.length - modeled.length,
    pricingSource: "Azure Retail List Pricing",
    pricingRegion: "West Europe",
    pricingBasis: "Azure Retail list",
    pricingCurrency: "USD",
    workflows: estimates,
    scenarios: [
      scenario("Optimized", optimized),
      scenario("Balance", balance),
      scenario("Peak", peak),
    ],
  };
}

function estimateWorkflow(
  workflow: CapacityWorkflow,
  settings: CapacitySettings,
): CapacityWorkflowEstimate {
  const workflowSettings = {
    ...settings,
    refreshIntervalMinutes: clampPositive(
      workflow.refreshIntervalMinutes ?? settings.refreshIntervalMinutes,
      settings.refreshIntervalMinutes,
      1,
      1440,
    ),
    sourceRowsPerRun: clampPositive(
      workflow.sourceRowsPerRun ?? settings.sourceRowsPerRun,
      settings.sourceRowsPerRun,
      1,
      100_000_000,
    ),
    sparkVcores: clampPositive(
      workflow.sparkVcores ?? settings.sparkVcores,
      settings.sparkVcores,
      2,
      512,
    ),
  };
  const notebookRuntimeOverride =
    workflow.notebookRuntimeSeconds != null &&
    Number.isFinite(workflow.notebookRuntimeSeconds) &&
    workflow.notebookRuntimeSeconds > 0
      ? clampPositive(workflow.notebookRuntimeSeconds, 60, 1, 86_400)
      : null;
  const runsPerDay = 1440 / workflowSettings.refreshIntervalMinutes;
  if (!workflow.profile) {
    return estimateNormalizedFallback(
      workflow,
      workflowSettings,
      runsPerDay,
      notebookRuntimeOverride,
    );
  }

  const profile = workflow.profile;
  const components = resolveComponents(workflow.recommendedTarget, profile.targetComponents);
  if (profile.coveredByLinkedMapping) {
    return {
      ...workflow,
      refreshIntervalMinutes: workflowSettings.refreshIntervalMinutes,
      sourceRowsPerRun: workflowSettings.sourceRowsPerRun,
      sparkVcores: workflowSettings.sparkVcores,
      notebookRuntimeSeconds: notebookRuntimeOverride,
      effectiveNotebookRuntimeSeconds: null,
      targetComponents: components,
      basis: "excluded",
      excluded: true,
      exclusionReason: "Mapping task is covered by its referenced mapping and taskflow.",
      dataflowCuSecondsPerRun: 0,
      notebookCuSecondsPerRun: 0,
      pipelineCuSecondsPerRun: 0,
      cuSecondsPerRun: 0,
      monthlyCuHours: 0,
      autoscaleSparkMonthlyCuHours: 0,
    };
  }

  const hasDataflow = components.includes("Dataflow Gen2");
  const hasNotebook = components.includes("Fabric Notebook");
  const hasPipeline = components.includes("Fabric Pipeline");
  const basis: CapacityWorkflowEstimate["basis"] =
    workflow.recommendedTarget === "Dataflow Gen2" &&
    components.length === 1 &&
    components[0] === "Dataflow Gen2"
      ? "calibrated"
      : "heuristic";

  let dataflowCuSeconds = 0;
  let dataflowCuRate = 0;
  if (hasDataflow) {
    const complexitySeconds = profile.complexityUnits * MODEL.secondsPerComplexityElement;
    const volumeSeconds = (workflowSettings.sourceRowsPerRun / 100) * MODEL.secondsPerHundredRows;
    const baseSeconds = Math.max(
      MODEL.minimumSecondsPerOutput,
      complexitySeconds,
      volumeSeconds,
    );
    const querySeconds =
      baseSeconds +
      (workflowSettings.sourceRowsPerRun / 1000) *
        profile.heavySteps *
        MODEL.secondsPerHeavyStepPerThousandRows;
    const outputs = Math.max(profile.destCount, 1);
    const overlap = 1 + (outputs - 1) * MODEL.extraOutputOverlap;
    dataflowCuSeconds =
      overlap *
      (Math.min(querySeconds, MODEL.cuRateThresholdSeconds) * MODEL.initialCuRate +
        Math.max(querySeconds - MODEL.cuRateThresholdSeconds, 0) * MODEL.subsequentCuRate) *
      MODEL.calibrationMultiplier;
    dataflowCuRate = querySeconds > 0 ? dataflowCuSeconds / querySeconds : 0;
  }

  let notebookCuSeconds = 0;
  let effectiveNotebookRuntimeSeconds: number | null = null;
  if (hasNotebook) {
    const sparkCu = workflowSettings.sparkVcores / 2;
    if (notebookRuntimeOverride !== null) {
      effectiveNotebookRuntimeSeconds = notebookRuntimeOverride;
    } else {
      const nbWeight = hasDataflow
        ? Math.max(
            1,
            profile.notebookSteps * 1.5 + Math.max(profile.totalSteps - profile.notebookSteps, 0) * 0.15,
          )
        : Math.max(1, profile.complexityUnits);
      effectiveNotebookRuntimeSeconds = Math.max(
        60,
        45 +
          nbWeight * 4 +
          (workflowSettings.sourceRowsPerRun / 50_000) * 5 +
          profile.heavySteps * (workflowSettings.sourceRowsPerRun / 1000) * 0.5,
      );
    }
    notebookCuSeconds = sparkCu * effectiveNotebookRuntimeSeconds;
  }

  let pipelineCuSeconds = 0;
  if (hasPipeline) {
    const orchestratedChildren = (hasDataflow ? 1 : 0) + (hasNotebook ? 1 : 0);
    const activityCount = Math.max(orchestratedChildren, 1) + profile.pipelineSteps;
    const orchestrationCu = activityCount * MODEL.pipelineOrchestrationCuSecondsPerActivity;
    const hasCopy = profile.pipelineSteps > 0 || !(hasDataflow || hasNotebook);
    const copySeconds = hasCopy
      ? MODEL.pipelineCopyBaseSeconds + (workflowSettings.sourceRowsPerRun / 100_000) * 10
      : 0;
    pipelineCuSeconds = orchestrationCu + copySeconds * MODEL.pipelineCopyCuPerSecond;
  }

  const autoscale = settings.sparkBillingMode === "autoscale";
  const cuSeconds = autoscale
    ? dataflowCuSeconds + pipelineCuSeconds
    : dataflowCuSeconds + notebookCuSeconds + pipelineCuSeconds;
  const autoscaleCuSeconds = autoscale ? notebookCuSeconds * (1 + MODEL.projectionVariation) : 0;
  const projected = cuSeconds * (1 + MODEL.projectionVariation);

  return {
    ...workflow,
    refreshIntervalMinutes: workflowSettings.refreshIntervalMinutes,
    sourceRowsPerRun: workflowSettings.sourceRowsPerRun,
    sparkVcores: workflowSettings.sparkVcores,
    notebookRuntimeSeconds: notebookRuntimeOverride,
    effectiveNotebookRuntimeSeconds,
    dataflowCuRate,
    targetComponents: components,
    basis,
    excluded: false,
    dataflowCuSecondsPerRun: dataflowCuSeconds,
    notebookCuSecondsPerRun: notebookCuSeconds,
    pipelineCuSecondsPerRun: pipelineCuSeconds,
    cuSecondsPerRun: projected,
    monthlyCuHours: projected * runsPerDay * settings.daysPerMonth / 3600,
    autoscaleSparkMonthlyCuHours: autoscaleCuSeconds * runsPerDay * settings.daysPerMonth / 3600,
  };
}

function estimateNormalizedFallback(
  workflow: CapacityWorkflow,
  settings: CapacitySettings,
  runsPerDay: number,
  notebookRuntimeOverride: number | null,
): CapacityWorkflowEstimate {
  const components = resolveComponents(workflow.recommendedTarget, "");
  const dataflow = Math.max(470.2, workflow.toolCount * 20);
  const sparkCu = settings.sparkVcores / 2;
  const defaultNotebookRuntime = Math.max(60, 45 + workflow.toolCount * 0.75);
  const hasNotebook = components.includes("Fabric Notebook");
  const effectiveNotebookRuntimeSeconds = hasNotebook
    ? (notebookRuntimeOverride ?? defaultNotebookRuntime)
    : null;
  const notebook = effectiveNotebookRuntimeSeconds !== null
    ? sparkCu * effectiveNotebookRuntimeSeconds
    : 0;
  const pipeline = 40;
  let dataflowCuSeconds = 0;
  let notebookCuSeconds = 0;
  let pipelineCuSeconds = 0;

  if (workflow.recommendedTarget === "Fabric Notebook") {
    notebookCuSeconds = notebook;
  } else if (workflow.recommendedTarget === "Fabric Pipeline") {
    pipelineCuSeconds = pipeline;
  } else if (workflow.recommendedTarget === "Mixed Fabric solution") {
    dataflowCuSeconds = dataflow;
    notebookCuSeconds = notebook;
    pipelineCuSeconds = pipeline;
  } else {
    dataflowCuSeconds = dataflow;
  }

  const autoscale = settings.sparkBillingMode === "autoscale";
  const cuSeconds = autoscale
    ? dataflowCuSeconds + pipelineCuSeconds
    : dataflowCuSeconds + notebookCuSeconds + pipelineCuSeconds;
  const autoscaleCuSeconds = autoscale ? notebookCuSeconds * (1 + MODEL.projectionVariation) : 0;
  const projected = cuSeconds * (1 + MODEL.projectionVariation);

  return {
    ...workflow,
    refreshIntervalMinutes: settings.refreshIntervalMinutes,
    sourceRowsPerRun: settings.sourceRowsPerRun,
    sparkVcores: settings.sparkVcores,
    notebookRuntimeSeconds: notebookRuntimeOverride,
    effectiveNotebookRuntimeSeconds,
    dataflowCuRate: dataflowCuSeconds > 0 ? MODEL.initialCuRate : 0,
    targetComponents: components,
    basis: "normalized heuristic",
    excluded: false,
    dataflowCuSecondsPerRun: dataflowCuSeconds,
    notebookCuSecondsPerRun: notebookCuSeconds,
    pipelineCuSecondsPerRun: pipelineCuSeconds,
    cuSecondsPerRun: projected,
    monthlyCuHours: projected * runsPerDay * settings.daysPerMonth / 3600,
    autoscaleSparkMonthlyCuHours: autoscaleCuSeconds * runsPerDay * settings.daysPerMonth / 3600,
  };
}

function resolveComponents(recommendedTarget: string, targetComponents: string): string[] {
  const parsed = targetComponents
    .split(",")
    .map((part) => part.trim())
    .filter((part) => fabricComponents.has(part));
  if (parsed.length > 0) return parsed;
  if (recommendedTarget === "Mixed Fabric solution") {
    return ["Dataflow Gen2", "Fabric Notebook", "Fabric Pipeline"];
  }
  if (fabricComponents.has(recommendedTarget)) {
    return [recommendedTarget];
  }
  return ["Dataflow Gen2"];
}

function clampPositive(value: number, fallback: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return fallback;
  return Math.min(Math.max(value, min), max);
}

// ADR-003 single Spark burst rule, mirroring SparkBurstRule.burst_base_cu in
// etl_target_fabric/capacity/catalog.py: divide by vCores per CU times the burst multiplier
// of the first SKU whose burst vCores cover the demand (vCores / 10 up to 20, else / 6).
export function sparkBurstCu(totalVcores: number): number {
  if (totalVcores <= 0) return 0;
  const tier =
    skuTiers.find((value) => sparkBurstVcores(value) >= totalVcores) ??
    skuTiers[skuTiers.length - 1];
  const multiplier = sparkBurstVcores(tier) / (tier * sparkBurst.baseVcoresPerCu);
  return totalVcores / (sparkBurst.baseVcoresPerCu * multiplier);
}

function sparkBurstVcores(tier: number): number {
  return (sparkBurst.burstVcoresBySku as Record<string, number>)[`F${tier}`];
}

function dataflowBurstCu(sortedDfCuRates: number[], concurrentDataflows: number): number {
  if (concurrentDataflows <= 0 || sortedDfCuRates.length === 0) return 0;
  const instantaneousCu = sortedDfCuRates
    .slice(0, concurrentDataflows)
    .reduce((total, value) => total + value, 0);
  const burstCu = instantaneousCu / dataflowBurst.engineBurstFactor;
  const parallelFloor =
    dataflowBurst.parallelTaskFloors.find(
      (floor) =>
        floor.maxConcurrentDataflows === null ||
        concurrentDataflows <= floor.maxConcurrentDataflows,
    )?.floorCu ?? 0;
  return Math.max(burstCu, parallelFloor);
}

function scenario(name: CapacityScenario["name"], requiredCu: number): CapacityScenario {
  const recommendedSku = skuFor(requiredCu);
  const prices = azureRetailCapacityPrices[recommendedSku];
  return {
    name,
    requiredCu,
    recommendedSku,
    paygMonthlyUsd: prices?.[0] ?? null,
    oneYearRiMonthlyUsd: prices?.[1] ?? null,
  };
}

function skuFor(requiredCu: number): string {
  if (requiredCu <= 0) return capacityCatalog.noDemandLabel;
  const tier = skuTiers.find((value) => requiredCu <= value);
  return tier ? `F${tier}` : capacityCatalog.overflowLabel;
}
