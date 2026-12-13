import type { Dispatch, SetStateAction } from "react";

import { Panel } from "@/components/assessment-ui";
import type { CapacitySettings, SparkBillingMode } from "@/lib/capacity-estimate";
import { sparkVcoreOptions } from "@/lib/capacity-planning";

const fieldClass = "mt-1 w-full rounded-lg border bg-background p-2.5 font-normal";

export function CapacityAssumptionsPanel({
  settings,
  setSettings,
}: {
  settings: CapacitySettings;
  setSettings: Dispatch<SetStateAction<CapacitySettings>>;
}) {
  return (
    <Panel title="Operational assumptions" subtitle="Adjust schedule, volume, Spark sizing, and capacity utilization for interactive F-SKU scenarios">
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4 xl:grid-cols-8">
        <label className="text-200 font-semibold">
          Refresh schedule
          <select
            className={fieldClass}
            value={settings.refreshIntervalMinutes}
            onChange={(event) =>
              setSettings((prev) => ({ ...prev, refreshIntervalMinutes: Number(event.target.value) }))
            }
          >
            <option value={1440}>Daily (1,440 min)</option>
            <option value={720}>Twice daily (720 min)</option>
            <option value={360}>Every 6 hours</option>
            <option value={60}>Hourly (60 min)</option>
          </select>
        </label>
        <label className="text-200 font-semibold">
          Source rows / run
          <input
            type="number"
            min={1}
            step={1000}
            className={fieldClass}
            value={settings.sourceRowsPerRun}
            onChange={(event) =>
              setSettings((prev) => ({ ...prev, sourceRowsPerRun: Number(event.target.value) || 1 }))
            }
          />
        </label>
        <label className="text-200 font-semibold">
          Spark vCores
          <select
            className={fieldClass}
            value={settings.sparkVcores}
            onChange={(event) =>
              setSettings((prev) => ({ ...prev, sparkVcores: Number(event.target.value) }))
            }
          >
            {sparkVcoreOptions.map((vcores) => (
              <option key={vcores} value={vcores}>
                {vcores} vCores
              </option>
            ))}
          </select>
        </label>
        <label className="text-200 font-semibold">
          Spark billing
          <select
            className={fieldClass}
            value={settings.sparkBillingMode}
            onChange={(event) =>
              setSettings((prev) => ({ ...prev, sparkBillingMode: event.target.value as SparkBillingMode }))
            }
          >
            <option value="capacity">Capacity F-SKU</option>
            <option value="autoscale">Autoscale Spark</option>
          </select>
        </label>
        <label className="text-200 font-semibold">
          Days / month
          <input
            type="number"
            min={1}
            max={366}
            className={fieldClass}
            value={settings.daysPerMonth}
            onChange={(event) =>
              setSettings((prev) => ({ ...prev, daysPerMonth: Number(event.target.value) || 31 }))
            }
          />
        </label>
        <label className="text-200 font-semibold">
          Utilization (%)
          <input
            type="number"
            min={10}
            max={100}
            className={fieldClass}
            value={Math.round(settings.targetUtilization * 100)}
            onChange={(event) =>
              setSettings((prev) => ({
                ...prev,
                targetUtilization: Math.min(Math.max(Number(event.target.value) || 80, 10), 100) / 100,
              }))
            }
          />
        </label>
        <label className="text-200 font-semibold">
          Interactive users
          <input
            type="number"
            min={0}
            max={10_000}
            className={fieldClass}
            value={settings.interactiveUsers}
            onChange={(event) =>
              setSettings((prev) => ({ ...prev, interactiveUsers: Number(event.target.value) || 0 }))
            }
          />
        </label>
        <label className="text-200 font-semibold">
          Peak overlap (%)
          <input
            type="number"
            min={5}
            max={100}
            step={5}
            className={fieldClass}
            value={settings.peakConcurrencyPercent}
            onChange={(event) =>
              setSettings((prev) => ({
                ...prev,
                peakConcurrencyPercent: Math.min(Math.max(Number(event.target.value) || 25, 5), 100),
              }))
            }
          />
        </label>
      </div>
    </Panel>
  );
}

export function CapacityLimitationsPanel({ settings }: { settings: CapacitySettings }) {
  return (
    <Panel title="Assumptions and limitations">
      <ul className="space-y-2 text-200 text-muted-foreground">
        <li>Calibrated Dataflow Gen2 curve uses persisted static complexity units, heavy steps, and output counts</li>
        <li>Notebook ({settings.sparkVcores / 2} Spark CUs), Pipeline, and Manual rework routes use heuristic assumptions</li>
        <li>Smoothed Minimum uses Fabric 24-hour background smoothing plus hourly-staggered concurrency under native burst ceilings (12× Dataflow/engine burst, 3× Spark burst vCores); Balanced adds moderate batch overlap on the F-SKU ladder; Peak sizes for {settings.peakConcurrencyPercent}% concurrent overlap and peak-day surge</li>
        <li>Storage, network egress, and Microsoft Fabric pricing remain excluded</li>
      </ul>
    </Panel>
  );
}
