---
title: Fabric Capacity Planning
description: Estimate preliminary Fabric capacity and Azure Retail or organization pricing from assessed ETL workflows
ms.date: 2026-12-13
ms.topic: how-to
---

## Capacity planning scope

The Capacity Planning tab converts static Alteryx and Informatica (PowerCenter
and IDMC) workflow evidence and analyst-supplied operating inputs into a
preliminary Fabric F-SKU range. The model covers:

* Dataflow Gen2 (calibrated workbook model using Alteryx or Informatica step weights)
* Fabric Notebook (heuristic Spark model using 1 Fabric CU = 2 Spark vCores)
* Fabric Pipeline (heuristic orchestration and copy activity model)
* Mixed Fabric solution (sums the active Dataflow, Notebook, and Pipeline components)
* Manual rework (indicative Dataflow-basis estimate from the reference workbook
  weights while redesign remains required)

Informatica PowerCenter and IDMC mappings use the Informatica step weights
(including Lookups at `0.65`, Aggregators at `0.10`, Sorters at `0.08`,
Unions/Normalizers at `0.12`, Update Strategy at `0.35`, and SQL/Stored
Proc/Java at `0.85`). Thin IDMC `MTT` mapping-task wrappers that reference an
assessed mapping in the same package are excluded from capacity totals to avoid
double-counting.

The application contains a deterministic Python implementation of the
calculator formulas, tool classifications, weights, and scenario logic. It
does not read the reference HTML, workbook, or PDF at runtime. Public Azure
Retail list monthly PAYG (`$160.60/CU-month`) and one-year reserved
(`$95.50/CU-month`) Fabric capacity prices for West Europe (USD) are built in
for F2 through F2048. Organization-specific commercial discounts are provided
through the optional `etl-pricing-org` plugin (entry point `etl_migration.pricing`)
and can be toggled on and customized in **Feature Administration**
(`/ui/admin/features`) or via `GET/PUT/DELETE /api/admin/pricing`. Prices above
F2048 remain unavailable.

> [!IMPORTANT]
> Capacity output is a planning estimate. Run representative workflows in
> Fabric and validate measured consumption in the Fabric Capacity Metrics app
> before purchasing or reserving capacity.

## Confirm workflow inputs

1. Complete an assessment.
2. Open **Capacity Planning**.
3. Review each modeled workflow.
4. Set the refresh interval, source rows per run, and optional Spark vCores or
   runtime seconds for Notebook routes.
5. Choose whether Notebook compute is included in the base F-SKU (default) or
   offloaded to **Autoscale Billing for Spark**, and adjust **Interactive
   users** (default `1`, or `0` for ETL-only sizing).
6. Select **Save & Recalculate** to accept the current values and update the
   estimate.

The initial values are one run per day, 1,000 source rows per run, and 8 Spark
vCores (4 Fabric CUs) with automatic runtime estimation. The Portfolio and
Capacity Planning views immediately display the assessment-based F-SKU labeled
with **Default assumptions** until you update and save custom operating inputs.

## Capacity and routing basis

The Fabric route of each workflow decides which model applies to it. Before
the route is confirmed, routes come from the static support-matrix mapping and
the pages show **Routing basis: static mapping**. Opening **Fabric Deployment**
confirms each route with the compilers (see
[Step 4 of the user guide](user-guide.md#step-4-generate-artifacts-and-dispatch-cicd)),
and the estimate is recalculated. On the synthetic sample estate of 15 Alteryx
workflows, monthly demand moves from 68.6 to 65.7 CU-hours. Among the routes
that change, two move from Dataflow Gen2 to Fabric Notebook, two gain a
Pipeline component, and one becomes Manual rework. Treat an estimate taken
before confirmation as provisional. Your saved
inputs are stored per workflow, so they are kept when the route changes. A
capacity export reflects the basis in effect when you export it.

The Dataflow Gen2 formula uses the largest of minimum duration, complexity
duration, and row-volume duration. Rows per run can therefore change without
changing Dataflow capacity when minimum or complexity duration remains larger.
The workflow row identifies the current driver and the approximate volume
threshold where row volume becomes the base-duration driver.

## Interpret scenarios

The page provides three concurrency scenarios grounded in Microsoft Fabric's 24-hour background smoothing and burst limits:

* Smoothed Minimum uses 24-hour background smoothing plus hourly-staggered concurrency under native Fabric burst ceilings (12x Dataflow/engine burst scale factor and 3x Spark burst vCores) and interactive demand
* Balanced adds operational surge headroom and moderate concurrent batch overlap on the F-SKU ladder
* Peak sizes for the configured concurrent batch overlap percentage (default 25%) and peak-day surge headroom, including Dataflow Gen2 burst/parallel-task limits and Spark burst vCore ceilings

Each workflow shows component CU-seconds (`DF`, `NB`, `PL`), total CU-seconds
per run, and monthly CU-hours. The F-SKU is a portfolio result because
workflows share capacity and can overlap. Switching to **Autoscale Billing for
Spark** removes Fabric Notebook demand from the base F-SKU scenarios and reports
Spark CU-hours per month separately. Each scenario also shows monthly PAYG and
one-year reserved Fabric capacity prices through F2048 using built-in Azure
Retail list pricing by default, or your configured organization discount profile
when **Organization Pricing Discounts** is enabled in `/ui/admin/features`.

## Understand exclusions

The capacity model excludes:

* Thin IDMC `MTT` mapping tasks whose referenced mapping is already modeled in the same package
* OneLake storage and network demand

Azure Retail list and organization discount rates are planning values for West
Europe, not a quote. Validate commercial terms before procurement.

Excluded workflows remain visible with a reason. The modeled coverage
percentage prevents a partial estimate from appearing to represent the entire
portfolio.

## Storage and exports

Mutable capacity inputs and settings are stored in the same local SQLite
database as assessment runs. They remain separate from the immutable
assessment result and are recomputed with the recorded capacity model version.

Use **Export JSON** for the complete estimate and model assumptions. Use
**Export CSV** for workflow inputs, status, exclusions, and CU contributions.

## Capacity catalog and pricing data

Sizing constants and list prices are packaged data files, not Python literals:

* `packages/etl-target-fabric/src/etl_target_fabric/capacity/data/fabric-sku-catalog.json`
  defines the F-SKU ladder, which SKUs are priced (F2 through F2048), the
  overflow label, the Spark burst table, the Dataflow Gen2 burst parameters, the
  Alteryx and Informatica complexity weights, and the reference Azure Retail
  Fabric prices with their `captured_at` date. `etl_target_fabric.capacity.catalog`
  loads it into read-only structures. The existing names in
  `etl_target_fabric.capacity.model`, such as `SKU_TIERS`, `PRICED_SKU_TIERS`,
  `WEIGHTS`, and `COUNT_KEYS`, remain available as aliases.
* `packages/etl-source-databricks/src/etl_source_databricks/data/azure-retail-westeurope-<YYYY-MM-DD>.json`
  holds the dated Azure Retail VM list rates (1,399 SKUs). The newest snapshot is
  used. A `null` reservation term means Azure publishes no reservation for that
  SKU; sizing keeps the previous behavior and uses the PAYG hourly rate for that
  term.
* `apps/etl-migration-assessment-app/src/lib/capacity-catalog.generated.json`
  is generated from the Fabric catalog by
  `node scripts/generate-capacity-catalog.mjs`. Add `--check` to verify it is
  current.

The Databricks plugin has no copy of the ladder: it depends on
`etl-target-fabric` and sizes its workload with
`etl_target_fabric.capacity.sizing`. `tests/test_capacity_catalog.py` checks
that the generated app JSON matches the Fabric catalog, so CI catches a stale
copy without Node.js. The app's TypeScript estimate is tested against the
Python characterization vectors in `capacity-estimate.spec.ts`. The app model
differs from the Python model in a few ways:

* It has no source-platform or target eligibility exclusions.
* It has no capacity floor and no balance-weight settings.
* It uses one `interactiveUsers` input.

### Spark burst rule

Every sizing path uses one Spark burst rule, recorded in
[ADR-003](../Architecture/ADR-003-capacity-burst-rule.md). The catalog's
`spark.burst_vcores_by_sku` table gives the concurrent Spark vCores each SKU
allows with burst at 2 vCores per CU: F2 allows 20 (5x its base), and F4 and
larger allow 3x their base (6 vCores per CU). Concurrent Spark vCores convert
to *burst-adjusted base CUs*: the vCores divided by the vCores per CU and the
burst multiplier of the first SKU that covers them. With 2 vCores per CU that
is `vCores / 10` up to 20 vCores and `vCores / 6` above. A different
`spark_vcores_per_cu` scales the table. Non-Spark base CUs add to the result,
and the total maps onto the CU ladder. Demand above F8192 is labeled
`Multiple capacities (>F8192)` everywhere.

Fabric `required_cu` values and Databricks `required_units` both report
burst-adjusted base CUs. For example, a 16-vCore notebook needs 1.6 CU and an
8-vCore Databricks job needs 0.8 CU; both fit F2.

### Pricing freshness

Databricks source capacity results built from the packaged pricing report
`pricing_captured_at` and `pricing_data_age_days`. When the data is older than
30 days, they also report `pricing_freshness_warning`. When a priced run uses a
SKU without published reservations, `pricing_ri_unavailable_skus` lists that SKU.
For Fabric estimates, call
`etl_target_fabric.capacity.model.capacity_pricing_freshness()` to get the same
age and warning for the reference list prices. The `CapacityPortfolioEstimate`
API schema is unchanged.

To refresh the VM price snapshot, run the opt-in maintenance script. It needs
network access, and it refuses to run under CI unless you pass `--allow-ci`:

```powershell
python scripts/refresh-azure-retail-pricing.py --dry-run
python scripts/refresh-azure-retail-pricing.py
```

The script pages through the public Azure Retail Prices API, with a per-request
timeout and a page cap. It validates each item and the output schema, then
writes a new dated snapshot next to the current one. SKUs the API no longer
returns keep their previous rates and are listed in `carried_forward_skus`.
Review the diff, then run the capacity tests before you commit. Fabric CU-month
rates come from the default pricing profile in `etl-migration-core`. If those
rates change, update `reference_list_prices` in the Fabric catalog and
regenerate the app JSON.

## Databricks Spark capacity sizing (model v1.4.0)

For Azure Databricks job telemetry workbooks (`.xlsx`), the `etl-source-databricks`
plugin translates observed-period executions directly into Fabric Spark F-SKU
scenarios (`Smoothed Minimum`, `Balanced`, and `Peak`, plus a non-burst `Base-Fit`
reference) using 1 Fabric CU = 2 Spark vCores, 1.0x runtime parity, and 0
minutes of session idle time per run by default (configurable via the workbook
`Assumptions` sheet).

The plugin extracts the workload: the largest run, the peak concurrent Spark
CUs, the worst rolling 24-hour CU-hours, and the workbook's non-Spark load.
`etl_target_fabric.capacity.sizing` sizes it with the Fabric catalog's Spark
burst rule. Each scenario's required CUs are the burst-adjusted Spark base CUs
plus the non-Spark concurrent CUs, floored by the worst 24-hour average.
`Balanced` uses the midpoint of the largest run and the peak. With the `Base`
sizing basis, raw Spark CUs (`vCores / spark_vcores_per_cu`) replace the
burst-adjusted value. The summary metrics `optimized_spark_cus`,
`balance_spark_cus`, and `peak_spark_cus` keep the raw Spark CUs.

Model v1.4.0 changed `required_units` and the `*_required_cus` metrics from raw
Spark CUs to burst-adjusted base CUs. Recommended SKUs and costs are unchanged
for Spark-only workloads; for example, a 24-vCore job reports 4.0 CUs on F4
instead of 12.0. Saved estimates from v1.3.0 show the older, larger numbers.

### Automatic invalid-row exclusion and incomplete-row handling

Each row on the inventory sheet is classified using the calculator validation rules:

* Valid rows (`Included`) contribute to observed Spark CU-hours, concurrency peaks, worst rolling 24-hour energy, reported DBUs, and VM compute costs.
* Incomplete input rows (blank `job_name`, no valid `start_time` or `end_time`, and blank `dbus` and `cost_usd`) are ignored so half-entered rows do not trigger warnings or alter results.
* Manually excluded rows (`RunSettings` `Include = N` on `Capacity Model`) are excluded from sizing and cost without counting as data-quality errors.
* Invalid rows (`Excluded - invalid input or VM mapping`) are auto-excluded and contribute zero DBUs, cost, CU-hours, and VM allocations. Rows are excluded for missing `job_name` (when other fields are populated), duplicate or invalid `RunSettings` keys, unparseable/negative/date-only timestamps, zero or negative duration, invalid worker counts (`avg_workers < 0`, `max_workers < avg_workers`, or non-integer `max_workers`), negative `dbus` or `cost_usd`, or unrecognized/duplicate/unpriced VM SKUs.

Relative offset timestamps (`d.hh.mm[.ss]`) and numeric Excel time-only values (`0 <= x < 1`) roll over `+1` day when `end_time < start_time`; full dated timestamps with `end_time <= start_time` are auto-excluded. Reporting period bounds are derived strictly from valid `Included` runs so corrupted timestamps on excluded rows cannot distort period hours or costs. Detail diagnostics are bounded to the first 250 excluded rows per workbook (`excluded_rows_truncated = "true"` when exceeded).

### Azure Databricks VM node-type catalog and pluggable pricing

VM node types resolve case-insensitively and accept both ARM names (`Standard_D4ads_v5`) and Azure pricing short display names (`D4ads v5`, `DS13 v2`, `NC24ads A100 v4`):

1. When the workbook includes a pricing sheet (`UBS Pricing` / `VMRates`), SKUs are matched against it first (rejecting duplicates across notations and zero/invalid rates when cached rates exist).
2. Valid official Azure Databricks VM SKUs missing from the pricing catalog resolve vCPUs from the built-in 1,239-SKU Azure Databricks catalog (covering `D`, `DS`, `DC`, `E`, `Eb`, `EC`, `F`, `FX`, `H`, `HB`, `HC`, `HX`, `L`, `M`, `NC`, `NCC`, `ND`, and `NV` series, exact `Dv2`/`DSv2` vCPU counts, and constrained-vCPU SKUs such as `Standard_E16-8ds_v5`). Capacity sizing includes these runs, while pricing reports `partial` and lists the unpriced valid SKUs (`pricing_unmapped_skus`).
3. Unrecognized, bogus, or non-VM strings (such as blanks, typos, or `serverless`) are auto-excluded as invalid.

By default, both Alteryx/Informatica and Databricks capacity sizing use built-in **Azure Retail list pricing** (West Europe, USD, 0% organization discount; 1,399 Azure Databricks VM SKUs, DBU list rate, and Fabric PAYG / 1-year reserved rates). Organization-specific commercial discounts (such as the optional `etl-pricing-org` plugin registered under the `etl_migration.pricing` entry-point group) are disabled by default and can be toggled on and customized directly in **Feature Administration** (`/ui/admin/features` -> **Organization Pricing Discounts** & **Organization Pricing & Discounts** editor, or via `GET/PUT/DELETE /api/admin/pricing`), or via `ENABLE_ORG_PRICING_DISCOUNTS = True` in the Fabric notebook. An uploaded workbook pricing sheet overrides built-in rates when present. Use **Export Source Capacity JSON** or **Export Invalid Rows CSV** (`GET /api/runs/{id}/source-capacity/invalid-rows.csv`) in the Desktop/Web UI, download `data/source-capacity.json` and `data/databricks-invalid-rows.csv` from the offline dashboard ZIP, or review the dedicated **Databricks Migration Assessment** Power BI report and Fabric App.
