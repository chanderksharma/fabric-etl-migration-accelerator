# ADR-003: One Spark burst rule for Fabric capacity sizing

## Status

Accepted — 2026-12-13, approved by the product owner. Option C is implemented.
The [Decision](#decision) and [Consequences](#consequences) sections record what
changed. The Context and Options sections describe the code as it was before
the change.

## Context

The accelerator sized Fabric F-SKUs in two places, and each applied Fabric's
Spark burst allowance (F2 bursts to 20 Spark vCores = 5x its 4 base vCores; F4
and larger burst to 3x base, 6 vCores per CU) with a different rule. WS2 step a
moved both rules into data without changing them, under clearly named keys in
`packages/etl-target-fabric/src/etl_target_fabric/capacity/data/fabric-sku-catalog.json`
(catalog schema 1):

| Rule | Catalog key | Code |
| --- | --- | --- |
| Fabric target piecewise divisor | `spark.burst_rules.fabric_target_piecewise` | `etl_target_fabric/capacity/model.py:1024` (`_spark_burst_cu`), used at `model.py:624`, `:644`, `:666`; app mirror `apps/etl-migration-assessment-app/src/lib/capacity-estimate.ts:580` |
| Databricks tier table | `spark.burst_rules.databricks_tier_table` (mirrored in `etl_source_databricks/data/fabric-sku-ladder.json`) | `etl_source_databricks/capacity.py:392` (`burst_fit`), `capacity.py:1569` (`_concurrency_tier`) |

**Fabric target rule.** Concurrent capacity-billed Spark vCores convert to a
*burst-adjusted base CU*: `vCores / 10` up to 20 vCores, otherwise `vCores / 6`.
That number is a `required_cu` term, compared with Dataflow Gen2, interactive and
smoothed background demand, and mapped onto the CU ladder.

**Databricks rule.** The required units are *raw Spark CUs*
(`vCores / spark_vcores_per_cu`, default 2). The tier is the first SKU whose
table burst vCores cover `peak vCores + non-Spark CUs x spark_vcores_per_cu x 3`
(and whose CUs cover the non-Spark CUs). The 24-hour energy fit is a separate
floor.

For pure Spark load the two rules pick the same SKU, because
`vCores / 6 <= T` is the same as `6T >= vCores`. They diverge in the following
ways:

1. **Meaning of "required CU".** The Fabric target reports burst-adjusted CUs.
   Databricks reports raw Spark CUs. The same 16 vCores read as 1.6 CU in one
   model and 8 CUs in the other.
2. **Shape.** The Fabric target formula is a continuous piecewise divisor with a
   step at 20 to 21 vCores (2.0 CU to 3.5 CU). Databricks uses a discrete lookup
   table.
3. **Configurability.** Databricks honors the workbook
   `spark_vcores_per_cu` assumption when it converts runs, but its burst table
   assumes 2. The Fabric target hard-codes 2 (10 = 5 x 2, 6 = 3 x 2).
4. **Composition with other load.** The Fabric target adds Spark burst CU to the
   Dataflow burst CU without the target-utilization divisor. Databricks adds
   non-Spark CUs as vCores at 3x burst.

### Examples from the characterization vectors

| Vector | Load | Current output |
| --- | --- | --- |
| Fabric `alteryx_notebook_capacity_spark` | One notebook, 16 vCores | Optimized/Balance/Peak `required_cu` 1.6, F2 |
| Databricks `two_overlapping_jobs_sales_domain` | One run, 8 vCores | `required_units` 4.0 CUs, F2 |
| Databricks `single_job_with_ubs_pricing_sheet` | One run, 24 vCores | `required_units` 12.0 CUs, F4 |
| Databricks `two_overlapping_jobs_full_estate` | Overlapping runs up to 32 vCores | 12 / 14 / 16 CUs, F4 / F8 / F8 |
| Databricks `six_staggered_burst_jobs` | Staggered runs up to 204 vCores | 32 / 67 / 102 CUs, F16 / F32 / F64 |

A reader who compares the Fabric and Databricks capacity pages sees a 16-vCore
notebook at "1.6 CU" and an 8-vCore Databricks job at "4 CUs". Both fit F2.

## Options

### A. Use raw Spark CUs everywhere (Databricks semantics on the CU ladder)

The Fabric target would report `vCores / 2` and map it onto the CU ladder
without burst.

This option overprovisions. `alteryx_notebook_capacity_spark` moves from
1.6 CU on F2 to 8.0 CU on F8, and the list price rises from $321.20 to
$1,284.80 a month. `alteryx_mixed_dataflow_notebook_pipeline` moves from
F2 / F4 / F4 to F8 / F8 / F8. It also contradicts Fabric's documented burst
behavior. Rejected.

### B. Use burst-adjusted base CUs everywhere (Fabric target semantics)

Databricks would report burst-adjusted CUs (`vCores / 10` up to 20, otherwise
`vCores / 6`) as `required_units`, with raw Spark CUs added as a separate
metric. Tier selection is unchanged.

### C. One catalog rule, two reported quantities (recommended)

This option keeps the tier table (`burst_vcores_by_tier`) as the single
canonical data. It derives one function,
`burst_base_cu(vcores, vcores_per_cu)`, from that table: the smallest
continuous CU whose ladder tier covers the vCores. Today's piecewise divisor is
the special case `vcores_per_cu = 2`.

1. Both models call that function from a shared helper in the catalog
   loaders. The Databricks mirror stays a data mirror checked by
   `tests/test_capacity_catalog.py`.
2. `required_cu` / `required_units` mean *burst-adjusted base CU* in both
   models. Databricks adds a `peak_spark_cus` metric for the raw value.
3. The table scales with `spark_vcores_per_cu`, so a workbook override is
   applied consistently.
4. Both models compose non-Spark load in the same way: base CUs add to base
   CUs, and the result is checked against the burst table.

## Recommendation

Adopt option C. It is a units-and-semantics change, not a sizing change: for
pure Spark load every recommended SKU stays the same, and pricing, which
follows the SKU, stays the same. It removes the duplicated rule, the 20/21
vCore step expressed in code, and the confusing side-by-side numbers.

## Decision

Option C was accepted on 2026-12-13 and implemented as follows.

### One rule in the catalog

* `fabric-sku-catalog.json` (now `schema_version` 2, `catalog_version`
  `2026.12.13`) holds a single rule: `spark.base_vcores_per_cu` (2) and
  `spark.burst_vcores_by_sku` (F2 20, F4 24, F8 48 ... F8192 49152). The
  `spark.burst_rules.fabric_target_piecewise` and
  `spark.burst_rules.databricks_tier_table` keys, and the Databricks
  `non_spark_burst_factor`, are removed.
* `etl_target_fabric.capacity.catalog.SparkBurstRule` derives everything from
  the table. `burst_tier(vcores, vcores_per_cu)` returns the first SKU whose
  burst vCores, scaled by `vcores_per_cu / base_vcores_per_cu`, cover the
  demand. `burst_base_cu(vcores, vcores_per_cu)` divides the vCores by
  `vcores_per_cu` times that SKU's burst multiplier (`burst vCores / (CUs x
  base vCores per CU)`: 5 for F2, 3 for F4 and larger; the largest SKU's
  multiplier above the ladder). At 2 vCores per CU this reproduces the former
  divisor exactly (`vCores / 10` up to 20 vCores, `vCores / 6` above), and the
  CU ladder tier of the result always equals the burst-table tier.
  `tests/test_capacity_catalog.py` checks both properties.
* `FabricSkuCatalog.ladder_tier()` and `sku_label()` map CUs onto the ladder.
  The catalog has one overflow label, `labels.overflow` =
  `Multiple capacities (>F8192)`, used by the Fabric model, the Databricks
  plugin and the app. The Databricks-only `EXCEEDS F8192` label and the app's
  shorter `Multiple capacities` label are gone.
* The Fabric model (`model.py`, `_spark_burst_cu`) and the app
  (`capacity-estimate.ts`, `sparkBurstCu`, reading `sparkBurst.burstVcoresBySku`
  from `capacity-catalog.generated.json`) call the same rule.

### Sizing behind the target package

* `etl_target_fabric.capacity.sizing.size_spark_workload()` is the shared
  sizing function. It takes target-neutral workload facts
  (`SparkWorkloadDemand`: concurrent Spark vCores with headroom applied,
  vCores per CU, concurrent non-Spark base CUs, the worst-24-hour energy rate,
  and the `burst` or `base` basis) and returns a `FabricCapacityFit`
  (concurrency CUs, required CUs, tier, SKU label).
* Composition is the same in both models: Spark burst-adjusted base CUs plus
  non-Spark base CUs, floored by the energy rate, mapped onto the CU ladder.
  The `base` sizing basis uses raw Spark CUs (`vCores / vcores_per_cu`) instead
  of the burst-adjusted value.
* `etl_source_databricks.capacity` now only extracts the workload (run
  timeline, peak and largest-run Spark CUs, worst rolling 24-hour CU-hours,
  workbook non-Spark assumptions) and prices DBU and VM costs. It calls
  `size_spark_workload()` for the Optimized (largest run), Balance (midpoint of
  the largest run and the peak, in Spark vCores) and Peak (peak concurrency)
  scenarios. Its `SKU_TIERS`, `BURST_VCORES`, `NON_SPARK_BURST_FACTOR` and
  `OVERFLOW_SKU_LABEL` aliases, `_concurrency_tier`, `_first_tier`,
  `_max_tier`, `fabric_sku_ladder.py` and `data/fabric-sku-ladder.json` are
  removed.

### Packaging choice

The ADR considered two ways to keep sizing behind the target package:

* **(a)** `etl-source-databricks` depends on `etl-target-fabric` and calls its
  shared sizing function.
* **(b)** The source plugin returns only a neutral workload profile, and the
  host (the Fabric provider or the accelerator runtime) performs the sizing.

We chose **(a)**. The host contract today is
`SourceCapacityAdapter.estimate_source_capacity()`, which returns a complete
`TargetCapacityResult` (tiers, required CUs and Fabric cost metrics that depend
on the fitted tiers), and the accelerator runtime calls it directly. Option (b)
needs a new SPI method and runtime changes, and the plugin already declares
itself a "Databricks inventory source and Fabric capacity-sizing plugin" that
returns `platform_id` `fabric`. `etl-portfolio-assessment` already depends on
`etl-target-fabric` the same way, and workspace dependencies are outside the
`requirements/*.in` lock inputs, so no lock file changes. The
`SparkWorkloadDemand` seam keeps option (b) a mechanical follow-up: when the
runtime can size source workloads through `TargetCapacityProvider`, the plugin
can return the demand facts and drop the dependency.

### Versions

* `etl_target_fabric.capacity.model.CAPACITY_MODEL_VERSION` 3.3.0 becomes
  3.4.0. Fabric outputs are unchanged, but the runtime cache identity
  (`accelerator/runtime/identity.py`) includes this version, so the bump
  invalidates cached capacity results computed with the old rule.
* `etl_source_databricks.capacity.MODEL_VERSION` 1.3.0 becomes 1.4.0.

## Consequences

`tests/fixtures/characterization/capacity-vectors.json` was regenerated with
`python tests/test_capacity_vectors.py`. Compared with the previous fixture:

* **Fabric vectors.** All 13 `fabric_cases` are identical. Only the fixture's
  `model_version` and `default_settings.model_version` change (3.3.0 to
  3.4.0).
* **Databricks vectors.** Only `required_units` changes. Every
  `recommended_tier`, `recommended_sku`, status and count stays the same.

  | Vector | Optimized | Balance | Peak | Tiers (unchanged) |
  | --- | --- | --- | --- | --- |
  | `two_overlapping_jobs_full_estate` | 12.0 to 4.0 | 14.0 to 4.667 | 16.0 to 5.333 | F4 / F8 / F8 |
  | `two_overlapping_jobs_sales_domain` | 4.0 to 0.8 | 4.0 to 0.8 | 4.0 to 0.8 | F2 / F2 / F2 |
  | `single_job_with_ubs_pricing_sheet` | 12.0 to 4.0 | 12.0 to 4.0 | 12.0 to 4.0 | F4 / F4 / F4 |
  | `six_staggered_burst_jobs` | 32.0 to 10.667 | 67.0 to 22.333 | 102.0 to 34.0 | F16 / F32 / F64 |

  These are the values predicted before sign-off.
* **Databricks summary metrics.** `optimized_required_cus`,
  `balance_required_cus` and `peak_required_cus` change in the same way. New
  metrics `optimized_spark_cus`, `balance_spark_cus` and `peak_spark_cus`
  report the raw Spark CUs (the former `required_units` before the non-Spark
  and energy terms). Workloads above F8192 now report
  `Multiple capacities (>F8192)` instead of `EXCEEDS F8192`.
* **Edge cases that can change a Databricks tier.** No characterization vector
  exercises them:
  * Non-Spark concurrent CUs in the F2 range. The old rule counted each
    non-Spark CU as 6 burst vCores (3x) against F2's 20; the new rule adds it as
    one base CU against F2's 2 CUs. For example, 8 Spark vCores plus 1.5
    non-Spark CUs moved from F2 to F4. From F4 upwards both rules agree.
  * A worst-24-hour energy rate between the Optimized and Peak demand. The old
    Balance midpoint mixed energy CUs with raw Spark CUs; the new one is the
    vCore midpoint, floored by the energy rate.
  * `sizing_headroom` above 1 with the `base` basis. Required CUs now include
    the headroom, matching the tier, which already did.
* **App.** `capacity-catalog.generated.json` carries `overflowLabel` and
  `sparkBurst.{baseVcoresPerCu, burstVcoresBySku}` instead of the piecewise
  divisor. `capacity-estimate.spec.ts` checks that `sparkBurstCu` reproduces
  the former divisor and still replays the Fabric vectors. Overflow demand in
  the app now reads `Multiple capacities (>F8192)`.
* **Risk.** Users who compare saved Databricks estimates across versions see
  smaller "required CU" numbers for the same SKU. The release notes call this
  out.
