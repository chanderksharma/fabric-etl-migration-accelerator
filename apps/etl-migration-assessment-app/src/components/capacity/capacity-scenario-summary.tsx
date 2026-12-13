import { Panel, Pill } from "@/components/assessment-ui";
import type { CapacityEstimate, CapacitySettings } from "@/lib/capacity-estimate";
import { capacityScenarioLabel, formatUsd } from "@/lib/capacity-planning";

export function CapacityProjectionBanner({
  estimate,
  hasStaticProfiles,
}: {
  estimate: CapacityEstimate;
  hasStaticProfiles: boolean;
}) {
  const balancedScenario = estimate.scenarios.find(
    (scenario) => scenario.name === "Balance",
  ) ?? estimate.scenarios[0];
  return (
    <div className="rounded-xl border border-brand bg-card p-5">
      <strong>
        {balancedScenario
          ? `Projected F-SKU (Balanced): ${balancedScenario.recommendedSku}`
          : "Capacity estimate unavailable"}
      </strong>
      <p className="mt-1 text-200 text-muted-foreground">
        {hasStaticProfiles
          ? "Balanced adds operational surge headroom and moderate concurrent batch overlap on the F-SKU ladder. Dataflow Gen2 estimates use persisted static complexity and heavy-step profiles (model v3.4.0); other routes use heuristic assumptions."
          : "Persisted static capacity profiles were not found for this run; falling back to normalized workflow counts. Run an assessment with the updated notebook to enable calibrated profile sizing."}
      </p>
    </div>
  );
}

export function CapacityScenarioSummary({
  estimate,
  settings,
  hasStaticProfiles,
}: {
  estimate: CapacityEstimate;
  settings: CapacitySettings;
  hasStaticProfiles: boolean;
}) {
  const modeledCount = estimate.workflows.length - estimate.excludedCount;
  return (
    <>
      <div className="grid gap-(--grid-gap) md:grid-cols-3">
        {estimate.scenarios.map((scenario) => (
          <Panel
            key={scenario.name}
            title={capacityScenarioLabel(scenario.name)}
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
              <Pill tone="warning">{capacityScenarioLabel(scenario.name)}</Pill>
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
        <Panel title="Model basis" subtitle="Capacity model v3.4.0">
          <p className="text-page-title font-semibold">{hasStaticProfiles ? "Calibrated" : "Heuristic"}</p>
          <p className="text-200 text-muted-foreground">
            {estimate.pricingRegion} · {estimate.pricingBasis} · {estimate.pricingSource}
          </p>
        </Panel>
      </div>
    </>
  );
}
