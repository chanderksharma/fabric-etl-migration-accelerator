"""Observed-period Databricks telemetry to Fabric Spark capacity sizing."""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from heapq import merge

from pydantic import JsonValue

from etl_migration_core.contracts.ir import EtlPackage
from etl_migration_core.contracts.spi import (
    ExcludedCapacityRow,
    PricingDiscountProfile,
    TargetCapacityRecommendation,
    TargetCapacityResult,
)
from etl_source_databricks.azure_retail_pricing import (
    HOURS_PER_MONTH,
    HOURS_PER_THREE_YEARS,
    HOURS_PER_YEAR,
    build_databricks_pricing_catalog,
    pricing_freshness,
)
from etl_source_databricks.vm_catalog import (
    lookup_databricks_vm_vcores,
    normalize_vm_sku_key,
)
from etl_target_fabric.capacity.catalog import FABRIC_SKU_CATALOG
from etl_target_fabric.capacity.sizing import (
    FabricCapacityFit,
    SizingBasis,
    SparkWorkloadDemand,
    size_spark_workload,
)

MODEL_VERSION = "1.4.0"
MAX_EXCLUDED_ROW_DETAILS = 250
STATUS_INCLUDED = "Included"
STATUS_INCOMPLETE = "Incomplete - awaiting input"
STATUS_EXCLUDED_MANUAL = "Excluded"
STATUS_EXCLUDED_INVALID = "Excluded - invalid input or VM mapping"
SPARK_VCORES_PER_CU = 2.0
FABRIC_RUNTIME_RATIO = 1.0
FABRIC_IDLE_MINUTES = 0.0
SIZING_HEADROOM = 1.0
ACTIVATION_BUFFER_MINUTES = 15.0
_EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=UTC)
_RELATIVE_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class _Run:
    start: float
    end: float
    source_hours: float
    average_cus: float
    maximum_cus: float
    selected_cus: float
    average_workers: float
    sku: str
    dbus: float
    worker_sku: str = ""


@dataclass(frozen=True, slots=True)
class _RowEvaluation:
    status: str
    run: _Run | None = None
    excluded_row: ExcludedCapacityRow | None = None


@dataclass(frozen=True, slots=True)
class _VmRateEntry:
    vcores: float | None
    payg_hour: float | None
    one_year_hour: float | None
    three_year_hour: float | None
    has_three_year: bool


@dataclass(frozen=True, slots=True)
class _RunSetting:
    include: str
    worker_sku_override: str
    start: float | None = None
    end: float | None = None


@dataclass(frozen=True, slots=True)
class _Assumptions:
    reference_hours_per_month: float = HOURS_PER_MONTH
    spark_vcores_per_cu: float = SPARK_VCORES_PER_CU
    fabric_runtime_ratio: float = FABRIC_RUNTIME_RATIO
    fabric_idle_minutes: float = FABRIC_IDLE_MINUTES
    sizing_headroom: float = SIZING_HEADROOM
    sizing_basis: str = "burst"
    worker_scenario: str = "average"
    non_spark_cu_hours_per_day: float = 0.0
    non_spark_concurrent_cus: float = 0.0
    activation_buffer_minutes: float = ACTIVATION_BUFFER_MINUTES
    long_run_threshold_hours: float = 24.0
    pricing_basis: str = ""
    vm_payg_discount: float | None = None
    vm_ri_discount: float | None = None
    dbu_discount: float | None = None
    dbu_list_unit_rate: float | None = None


@dataclass(frozen=True, slots=True)
class _RunSettingsIndex:
    by_job_exact: dict[str, tuple[_RunSetting, ...]]
    by_job_default: dict[str, tuple[_RunSetting, ...]]

    def resolve(
        self, job_name: str, start: float | None, end: float | None
    ) -> _RunSetting | None:
        if not job_name:
            return None
        if start is not None and end is not None:
            exact_matches = [
                entry
                for entry in self.by_job_exact.get(job_name, ())
                if entry.start is not None
                and entry.end is not None
                and abs(entry.start - start) < (1.0 / 86400.0)
                and abs(entry.end - end) < (1.0 / 86400.0)
            ]
            if len(exact_matches) > 1:
                return _RunSetting(
                    include="DUPLICATE SETTINGS KEY",
                    worker_sku_override=exact_matches[0].worker_sku_override,
                )
            if len(exact_matches) == 1:
                return exact_matches[0]
        job_matches = self.by_job_default.get(job_name, ())
        if len(job_matches) > 1:
            return _RunSetting(
                include="DUPLICATE SETTINGS KEY",
                worker_sku_override=job_matches[0].worker_sku_override,
            )
        if len(job_matches) == 1:
            return job_matches[0]
        return None


def _parse_assumptions(raw: JsonValue) -> _Assumptions:
    if not isinstance(raw, dict):
        return _Assumptions()
    ref_hours = _number(raw.get("reference_hours_per_month"), null_as_zero=False)
    vcores = _number(raw.get("spark_vcores_per_cu"), null_as_zero=False)
    ratio = _number(raw.get("fabric_runtime_ratio"), null_as_zero=False)
    idle = _number(raw.get("fabric_idle_minutes_per_run"), null_as_zero=False)
    headroom = _number(raw.get("sizing_headroom"), null_as_zero=False)
    ns_cuh = _number(raw.get("non_spark_cu_hours_per_day"), null_as_zero=False)
    ns_cu = _number(raw.get("non_spark_concurrent_cus"), null_as_zero=False)
    act_buf = _number(raw.get("activation_buffer_minutes"), null_as_zero=False)
    long_thr = _number(raw.get("long_run_threshold_hours"), null_as_zero=False)
    raw_basis = str(raw.get("sizing_basis") or "").strip().casefold()
    raw_worker = str(raw.get("worker_scenario") or "").strip().casefold()
    raw_pricing_basis = str(raw.get("pricing_basis") or "").strip()
    vm_payg_disc = _number(raw.get("vm_payg_discount"), null_as_zero=False)
    vm_ri_disc = _number(raw.get("vm_ri_discount"), null_as_zero=False)
    dbu_disc = _number(raw.get("dbu_discount"), null_as_zero=False)
    dbu_list = _number(raw.get("dbu_list_unit_rate"), null_as_zero=False)
    return _Assumptions(
        reference_hours_per_month=(
            ref_hours if ref_hours is not None and ref_hours > 0 else HOURS_PER_MONTH
        ),
        spark_vcores_per_cu=(
            vcores if vcores is not None and vcores > 0 else SPARK_VCORES_PER_CU
        ),
        fabric_runtime_ratio=(
            ratio if ratio is not None and ratio > 0 else FABRIC_RUNTIME_RATIO
        ),
        fabric_idle_minutes=(
            idle if idle is not None and idle >= 0 else FABRIC_IDLE_MINUTES
        ),
        sizing_headroom=(
            headroom if headroom is not None and headroom >= 1 else SIZING_HEADROOM
        ),
        sizing_basis="base" if raw_basis == "base" else "burst",
        worker_scenario="maximum" if raw_worker == "maximum" else "average",
        non_spark_cu_hours_per_day=(
            ns_cuh if ns_cuh is not None and ns_cuh >= 0 else 0.0
        ),
        non_spark_concurrent_cus=(
            ns_cu if ns_cu is not None and ns_cu >= 0 else 0.0
        ),
        activation_buffer_minutes=(
            act_buf
            if act_buf is not None and act_buf >= 0
            else ACTIVATION_BUFFER_MINUTES
        ),
        long_run_threshold_hours=(
            long_thr if long_thr is not None and long_thr > 0 else 24.0
        ),
        pricing_basis=raw_pricing_basis,
        vm_payg_discount=(
            vm_payg_disc
            if vm_payg_disc is not None and 0 <= vm_payg_disc < 1
            else None
        ),
        vm_ri_discount=(
            vm_ri_disc
            if vm_ri_disc is not None and 0 <= vm_ri_disc < 1
            else None
        ),
        dbu_discount=(
            dbu_disc if dbu_disc is not None and 0 <= dbu_disc < 1 else None
        ),
        dbu_list_unit_rate=(
            dbu_list if dbu_list is not None and dbu_list > 0 else None
        ),
    )


def estimate_capacity(
    package: EtlPackage,
    business_domain: str = "",
    mappings: dict[str, str] | None = None,
    *,
    pricing_profile: PricingDiscountProfile | None = None,
    now: datetime | None = None,
) -> TargetCapacityResult:
    """Reproduce the calculator's observed-period Databricks-to-Fabric sizing.

    ``now`` is the clock used for pricing freshness metrics (defaults to the current UTC time).
    """
    raw_capacity = package.metadata.get("databricks_capacity")
    capacity = raw_capacity if isinstance(raw_capacity, dict) else {}
    assumptions = _parse_assumptions(capacity.get("assumptions"))
    raw_vm_vcores = capacity.get("vm_vcores")
    vm_vcores = (
        {
            normalize_vm_sku_key(str(key)): int(value)
            for key, value in raw_vm_vcores.items()
            if isinstance(value, int | float)
            and not isinstance(value, bool)
            and int(value) > 0
            and normalize_vm_sku_key(str(key))
        }
        if isinstance(raw_vm_vcores, dict)
        else {}
    )
    raw_pricing = capacity.get("ubs_pricing")
    workbook_has_pricing = isinstance(raw_pricing, dict) and bool(raw_pricing)
    pricing: dict[str, JsonValue] = (
        raw_pricing
        if isinstance(raw_pricing, dict) and raw_pricing
        else build_databricks_pricing_catalog(pricing_profile)
    )
    vm_rate_catalog, duplicate_vm_skus = _parse_vm_rate_catalog(
        pricing, assumptions
    )
    catalog_has_rates = any(
        entry.payg_hour is not None or entry.one_year_hour is not None
        for entry in vm_rate_catalog.values()
    )
    run_settings = _parse_run_settings(capacity.get("run_settings"))

    included: list[_Run] = []
    excluded_rows: list[ExcludedCapacityRow] = []
    invalid_runs = 0
    incomplete_runs = 0
    manually_excluded_runs = 0
    long_runs = 0
    domain_mappings = mappings or {}
    sku_vcore_cache: dict[str, int | None] = dict(vm_vcores)
    for fields in _iter_run_fields(capacity):
        if (
            business_domain
            and _fields_business_domain(fields[0], fields[8], domain_mappings)
            != business_domain
        ):
            continue
        evaluation = _evaluate_run_fields(
            fields,
            sku_vcore_cache=sku_vcore_cache,
            vm_rate_catalog=vm_rate_catalog,
            duplicate_vm_skus=duplicate_vm_skus,
            catalog_has_rates=catalog_has_rates,
            run_settings=run_settings,
            assumptions=assumptions,
        )
        if evaluation.status == STATUS_INCOMPLETE:
            incomplete_runs += 1
            continue
        if evaluation.status == STATUS_EXCLUDED_MANUAL:
            manually_excluded_runs += 1
            continue
        if evaluation.status == STATUS_EXCLUDED_INVALID or evaluation.run is None:
            invalid_runs += 1
            if (
                evaluation.excluded_row is not None
                and len(excluded_rows) < MAX_EXCLUDED_ROW_DETAILS
            ):
                excluded_rows.append(evaluation.excluded_row)
            continue
        included.append(evaluation.run)
        long_runs += evaluation.run.source_hours > assumptions.long_run_threshold_hours

    excluded = invalid_runs + manually_excluded_runs
    input_runs = len(included) + excluded
    invalid_label = _invalid_count_label(invalid_runs)
    metrics: dict[str, float | int | str] = {
        "input_runs": input_runs,
        "included_runs": len(included),
        "excluded_runs": excluded,
        "invalid_runs": invalid_runs,
        "incomplete_runs": incomplete_runs,
        "manually_excluded_runs": manually_excluded_runs,
        "excluded_rows_shown": len(excluded_rows),
        "excluded_rows_truncated": (
            "true" if invalid_runs > len(excluded_rows) else "false"
        ),
        "long_run_warnings": long_runs,
        "worker_scenario": assumptions.worker_scenario,
        "sizing_basis": assumptions.sizing_basis,
        "spark_vcores_per_cu": assumptions.spark_vcores_per_cu,
        "fabric_runtime_ratio": assumptions.fabric_runtime_ratio,
        "fabric_idle_minutes_per_run": assumptions.fabric_idle_minutes,
        "sizing_headroom": assumptions.sizing_headroom,
        "vm_mapping_method": (
            "embedded_vm_catalog"
            if (workbook_has_pricing or vm_vcores)
            else "builtin_databricks_vm_catalog"
        ),
        "vm_mapping_confirmed": (
            "true" if (workbook_has_pricing or vm_vcores) else "false"
        ),
        "pricing_included": "false",
        "code_generation_supported": "false",
        "confidence_warning": (
            f"WARNING: {invalid_label} auto-excluded" if invalid_runs > 0 else ""
        ),
    }
    if not included:
        metrics["status_detail"] = "BLOCKED - no valid runs"
        return TargetCapacityResult(
            platform_id="fabric",
            provider_version="1.0.0",
            model_version=MODEL_VERSION,
            status="blocked",
            asset_count=input_runs,
            modeled_count=0,
            excluded_count=excluded,
            summary_metrics=metrics,
            excluded_rows=tuple(excluded_rows),
        )

    reporting_start = math.floor(min(run.start for run in included))
    reporting_end = math.floor(max(run.end for run in included)) + 1
    peak_average, peak_maximum, observed_cu_hours, rolling_24h = _timeline_metrics(
        included, reporting_start, reporting_end, assumptions
    )
    reported_dbus = sum(run.dbus for run in included)
    source_overlap_hours = sum(run.source_hours for run in included)
    if (
        observed_cu_hours == 0
        and source_overlap_hours == 0
        and reported_dbus == 0
        and assumptions.non_spark_cu_hours_per_day == 0
        and assumptions.non_spark_concurrent_cus == 0
    ):
        metrics["status_detail"] = "BLOCKED - no activity in reporting window"
        return TargetCapacityResult(
            platform_id="fabric",
            provider_version="1.0.0",
            model_version=MODEL_VERSION,
            status="blocked",
            asset_count=input_runs,
            modeled_count=len(included),
            excluded_count=excluded,
            summary_metrics=metrics,
            excluded_rows=tuple(excluded_rows),
        )

    peak_selected = (
        peak_maximum if assumptions.worker_scenario == "maximum" else peak_average
    )
    ns_cus = assumptions.non_spark_concurrent_cus
    ns_cuh_day = assumptions.non_spark_cu_hours_per_day
    energy_required = (rolling_24h * assumptions.sizing_headroom + ns_cuh_day) / 24
    largest_run = max(run.selected_cus for run in included)
    balance_spark = largest_run + (peak_selected - largest_run) * 0.5
    # ADR-003: this plugin extracts the workload facts; etl_target_fabric sizes them with
    # the catalog's single Spark burst rule, so required CUs are burst-adjusted base CUs.
    optimized = _size_fabric(largest_run, assumptions, energy_required)
    balance = _size_fabric(balance_spark, assumptions, energy_required)
    peak = _size_fabric(peak_selected, assumptions, energy_required)
    burst_fit = _size_fabric(peak_selected, assumptions, basis="burst").tier
    base_fit = _size_fabric(peak_selected, assumptions, basis="base").tier
    energy_fit = FABRIC_SKU_CATALOG.ladder_tier(energy_required)
    optimized_fit = optimized.tier
    balance_fit = balance.tier
    peak_fit = peak.tier
    recommended = optimized_fit
    reporting_period_hours = (reporting_end - reporting_start) * 24
    if ns_cuh_day > 0 or ns_cus > 0:
        scheduled_hours = float(reporting_period_hours)
    else:
        scheduled_hours = _union_hours(
            [
                (
                    max(
                        float(reporting_start),
                        run.start - assumptions.activation_buffer_minutes / 1440,
                    ),
                    min(
                        float(reporting_end),
                        run.start
                        + (
                            run.source_hours * assumptions.fabric_runtime_ratio
                            + assumptions.fabric_idle_minutes / 60
                        )
                        / 24
                        + assumptions.activation_buffer_minutes / 1440,
                    ),
                )
                for run in included
            ]
        )
    metrics.update(
        {
            "status_detail": (
                f"PROVISIONAL ({invalid_label} auto-excluded)"
                if invalid_runs > 0
                else "PROVISIONAL"
            ),
            "reporting_period_hours": reporting_period_hours,
            "reported_dbus": reported_dbus,
            "observed_spark_cu_hours": observed_cu_hours,
            "peak_average_allocation_cus": peak_average,
            "peak_maximum_worker_cus": peak_maximum,
            "worst_rolling_24h_cu_hours": rolling_24h,
            "observed_scheduled_hours": scheduled_hours,
            "burst_fit_sku": _format_sku(burst_fit),
            "base_fit_sku": _format_sku(base_fit),
            "energy_fit_sku": _format_sku(energy_fit),
            "optimized_spark_cus": largest_run,
            "balance_spark_cus": balance_spark,
            "peak_spark_cus": peak_selected,
            "optimized_required_cus": optimized.required_cu,
            "balance_required_cus": balance.required_cu,
            "peak_required_cus": peak.required_cu,
            "optimized_sku": optimized.sku,
            "balance_sku": balance.sku,
            "peak_sku": peak.sku,
            "recommended_sku": _format_sku(recommended),
            "exceeds_max_sku": (
                "true" if (recommended is None or peak_fit is None) else "false"
            ),
        }
    )
    metrics.update(
        _pricing_metrics(
            included,
            pricing,
            optimized_fit,
            peak_fit,
            reporting_period_hours,
            assumptions.reference_hours_per_month,
            assumptions,
            vm_rate_catalog,
            balanced_cus=balance_fit,
            now=now,
        )
    )
    return TargetCapacityResult(
        platform_id="fabric",
        provider_version="1.0.0",
        model_version=MODEL_VERSION,
        status="provisional",
        asset_count=input_runs,
        modeled_count=len(included),
        excluded_count=excluded,
        summary_metrics=metrics,
        recommendations=tuple(
            TargetCapacityRecommendation(
                scenario=name,
                required_units=fit.required_cu,
                unit_label="CUs",
                recommended_tier=fit.sku,
            )
            for name, fit in (("Optimized", optimized), ("Balance", balance), ("Peak", peak))
        ),
        excluded_rows=tuple(excluded_rows),
    )


_RunFields = tuple[
    JsonValue,  # job_name
    JsonValue,  # dbus
    JsonValue,  # cost_usd
    JsonValue,  # start_time
    JsonValue,  # end_time
    JsonValue,  # driver_node_type
    JsonValue,  # max_workers
    JsonValue,  # avg_workers
    JsonValue,  # business_domain
    JsonValue,  # source_row
]

_EXPECTED_RUN_KEYS = (
    "job_name",
    "dbus",
    "cost_usd",
    "start_time",
    "end_time",
    "driver_node_type",
    "max_workers",
    "avg_workers",
    "business_domain",
    "source_row",
)


def _iter_run_fields(capacity: dict[str, JsonValue]) -> Iterator[_RunFields]:
    raw_rows = capacity.get("runs")
    if not isinstance(raw_rows, list):
        return
    raw_columns = capacity.get("run_columns")
    column_count = 0
    col_map: tuple[int | None, ...] = ()
    if raw_columns is not None:
        if not isinstance(raw_columns, list):
            raise ValueError("Databricks capacity run_columns must be a list")
        index_by_name: dict[str, int] = {}
        for idx, column in enumerate(raw_columns):
            if not isinstance(column, str):
                raise ValueError("Databricks capacity run_columns must contain column names")
            index_by_name[column] = idx
        column_count = len(raw_columns)
        col_map = tuple(index_by_name.get(key) for key in _EXPECTED_RUN_KEYS)
    c0, c1, c2, c3, c4, c5, c6, c7, c8, c9 = (
        col_map if col_map else (None,) * 10
    )
    for row in raw_rows:
        if isinstance(row, list):
            if not column_count or len(row) != column_count:
                raise ValueError("Databricks compact capacity row does not match run_columns")
            yield (
                row[c0] if c0 is not None else None,
                row[c1] if c1 is not None else None,
                row[c2] if c2 is not None else None,
                row[c3] if c3 is not None else None,
                row[c4] if c4 is not None else None,
                row[c5] if c5 is not None else None,
                row[c6] if c6 is not None else None,
                row[c7] if c7 is not None else None,
                row[c8] if c8 is not None else None,
                row[c9] if c9 is not None else None,
            )
        elif isinstance(row, dict):
            yield (
                row.get("job_name"),
                row.get("dbus"),
                row.get("cost_usd"),
                row.get("start_time"),
                row.get("end_time"),
                row.get("driver_node_type"),
                row.get("max_workers"),
                row.get("avg_workers"),
                row.get("business_domain"),
                row.get("source_row"),
            )


def _timeline_metrics(
    runs: list[_Run],
    reporting_start: int,
    reporting_end: int,
    assumptions: _Assumptions = _Assumptions(),
) -> tuple[float, float, float, float]:
    events: dict[float, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    events[float(reporting_start)]
    events[float(reporting_end)]
    observed_cu_hours = 0.0
    for run in runs:
        start, end, _run = _modeled_interval(
            run, reporting_start, reporting_end, assumptions
        )
        if end <= start:
            continue
        start_bucket = events[start]
        start_bucket[0] += run.average_cus
        start_bucket[1] += run.maximum_cus
        start_bucket[2] += 1.0
        end_bucket = events[end]
        end_bucket[0] -= run.average_cus
        end_bucket[1] -= run.maximum_cus
        end_bucket[2] -= 1.0
        observed_cu_hours += run.selected_cus * (end - start) * 24
    times = sorted(events)
    levels: list[float] = []
    areas: list[float] = []
    average = maximum = peak_average = peak_maximum = area = 0.0
    selected_level = 0.0
    use_max = assumptions.worker_scenario == "maximum"
    active = 0
    previous = times[0]
    for point in times:
        area += selected_level * (point - previous)
        areas.append(area)
        delta_average, delta_maximum, delta_active = events.pop(point)
        active += int(delta_active)
        if active <= 0:
            average = 0.0
            maximum = 0.0
        else:
            average += delta_average
            maximum += delta_maximum
        selected_level = maximum if use_max else average
        levels.append(selected_level)
        peak_average = max(peak_average, average)
        peak_maximum = max(peak_maximum, maximum)
        previous = point

    def integral(point: float) -> float:
        if point <= times[0]:
            return 0.0
        if point >= times[-1]:
            return areas[-1]
        index = bisect_right(times, point) - 1
        return areas[index] + levels[index] * (point - times[index])

    # Window extrema occur when either edge crosses an allocation event.
    rolling_24h = max(
        (integral(point + 1) - integral(point)) * 24
        for point in merge(times, (point - 1 for point in times))
    )
    return peak_average, peak_maximum, observed_cu_hours, rolling_24h


@dataclass(frozen=True, slots=True)
class _EffectivePricingControls:
    pricing_basis: str
    is_microsoft_list: bool
    dbu_list_unit_rate: float | None
    dbu_discount: float | None
    vm_payg_discount: float | None
    vm_ri_discount: float | None
    recompute_vm_from_list: bool
    recompute_dbu_from_list: bool


def _resolve_pricing_controls(
    pricing: dict[str, JsonValue],
    assumptions: _Assumptions,
) -> _EffectivePricingControls:
    pricing_basis_raw = str(pricing.get("pricing_basis") or "").strip()
    pricing_basis = assumptions.pricing_basis or pricing_basis_raw
    is_microsoft_list = pricing_basis.casefold() in {
        "microsoft list",
        "azure retail list",
    }
    basis_overridden = bool(
        assumptions.pricing_basis
        and assumptions.pricing_basis.casefold() != pricing_basis_raw.casefold()
    )
    raw_dbu_disc = (
        assumptions.dbu_discount
        if assumptions.dbu_discount is not None
        else _number(pricing.get("dbu_discount"), null_as_zero=False)
    )
    raw_vm_payg_disc = (
        assumptions.vm_payg_discount
        if assumptions.vm_payg_discount is not None
        else _number(pricing.get("vm_payg_discount"), null_as_zero=False)
    )
    raw_vm_ri_disc = (
        assumptions.vm_ri_discount
        if assumptions.vm_ri_discount is not None
        else _number(pricing.get("vm_ri_discount"), null_as_zero=False)
    )
    dbu_list = (
        assumptions.dbu_list_unit_rate
        if assumptions.dbu_list_unit_rate is not None
        else _number(pricing.get("dbu_list_unit_rate"), null_as_zero=False)
    )
    effective_dbu_disc = 0.0 if is_microsoft_list else raw_dbu_disc
    effective_vm_payg_disc = 0.0 if is_microsoft_list else raw_vm_payg_disc
    effective_vm_ri_disc = 0.0 if is_microsoft_list else raw_vm_ri_disc
    recompute_vm = basis_overridden or (
        assumptions.vm_payg_discount is not None
        or assumptions.vm_ri_discount is not None
    )
    recompute_dbu = basis_overridden or (
        assumptions.dbu_discount is not None
        or assumptions.dbu_list_unit_rate is not None
    )
    return _EffectivePricingControls(
        pricing_basis=pricing_basis,
        is_microsoft_list=is_microsoft_list,
        dbu_list_unit_rate=dbu_list,
        dbu_discount=effective_dbu_disc,
        vm_payg_discount=effective_vm_payg_disc,
        vm_ri_discount=effective_vm_ri_disc,
        recompute_vm_from_list=recompute_vm,
        recompute_dbu_from_list=recompute_dbu,
    )


def _resolve_vm_entry_rates(
    raw_rate: dict[str, JsonValue],
    controls: _EffectivePricingControls,
    *,
    has_three_year: bool,
) -> tuple[float | None, float | None, float | None]:
    payg_cached = _number(raw_rate.get("payg_hour"), null_as_zero=False)
    y1_cached = _number(raw_rate.get("one_year_hour"), null_as_zero=False)
    y3_cached = _number(raw_rate.get("three_year_hour"), null_as_zero=False)
    payg_list = _number(raw_rate.get("payg_list_hour"), null_as_zero=False)
    y1_list_term = _number(raw_rate.get("one_year_list_term"), null_as_zero=False)
    y3_list_term = _number(raw_rate.get("three_year_list_term"), null_as_zero=False)

    can_compute_payg = (
        payg_list is not None
        and payg_list > 0
        and controls.vm_payg_discount is not None
    )
    if can_compute_payg and (controls.recompute_vm_from_list or payg_cached is None):
        assert payg_list is not None and controls.vm_payg_discount is not None
        payg_hour: float | None = payg_list * (1.0 - controls.vm_payg_discount)
    else:
        payg_hour = payg_cached

    can_compute_ri = controls.vm_ri_discount is not None
    if (
        can_compute_ri
        and (controls.recompute_vm_from_list or y1_cached is None)
        and (y1_list_term is not None or payg_hour is not None)
    ):
        assert controls.vm_ri_discount is not None
        if y1_list_term is not None and y1_list_term > 0:
            one_year_hour: float | None = (y1_list_term / HOURS_PER_YEAR) * (
                1.0 - controls.vm_ri_discount
            )
        elif payg_list is not None and payg_hour is not None:
            one_year_hour = payg_hour
        else:
            one_year_hour = y1_cached
    else:
        one_year_hour = y1_cached

    if (
        has_three_year
        and can_compute_ri
        and (controls.recompute_vm_from_list or y3_cached is None)
        and (y3_list_term is not None or payg_hour is not None)
    ):
        assert controls.vm_ri_discount is not None
        if y3_list_term is not None and y3_list_term > 0:
            three_year_hour: float | None = (y3_list_term / HOURS_PER_THREE_YEARS) * (
                1.0 - controls.vm_ri_discount
            )
        elif payg_list is not None and payg_hour is not None:
            three_year_hour = payg_hour
        else:
            three_year_hour = y3_cached
    else:
        three_year_hour = y3_cached

    return payg_hour, one_year_hour, three_year_hour


def _parse_vm_rate_catalog(
    pricing: dict[str, JsonValue],
    assumptions: _Assumptions = _Assumptions(),
) -> tuple[dict[str, _VmRateEntry], frozenset[str]]:
    raw_vm_rates = pricing.get("vm_rates")
    if not isinstance(raw_vm_rates, dict) or not raw_vm_rates:
        return {}, frozenset()
    has_three_year_flag = pricing.get("has_three_year_rates") is True
    controls = _resolve_pricing_controls(pricing, assumptions)
    catalog: dict[str, _VmRateEntry] = {}
    collision_duplicates: set[str] = set()
    for sku, raw_rate in raw_vm_rates.items():
        if not isinstance(sku, str) or not isinstance(raw_rate, dict):
            continue
        key = normalize_vm_sku_key(sku)
        if not key:
            continue
        if key in catalog:
            collision_duplicates.add(key)
            continue
        has_3y = has_three_year_flag or ("three_year_hour" in raw_rate)
        payg_hour, one_year_hour, three_year_hour = _resolve_vm_entry_rates(
            raw_rate, controls, has_three_year=has_3y
        )
        catalog[key] = _VmRateEntry(
            vcores=_number(raw_rate.get("vcores"), null_as_zero=False),
            payg_hour=payg_hour,
            one_year_hour=one_year_hour,
            three_year_hour=three_year_hour,
            has_three_year=has_3y,
        )
    raw_dups = pricing.get("duplicate_vm_skus")
    explicit_duplicates = (
        {
            normalize_vm_sku_key(str(sku))
            for sku in raw_dups
            if isinstance(sku, str) and normalize_vm_sku_key(sku)
        }
        if isinstance(raw_dups, list)
        else set()
    )
    return catalog, frozenset(explicit_duplicates | collision_duplicates)


def _parse_run_settings(raw_settings: JsonValue) -> _RunSettingsIndex:
    by_job_exact: dict[str, list[_RunSetting]] = defaultdict(list)
    by_job_default: dict[str, list[_RunSetting]] = defaultdict(list)
    if isinstance(raw_settings, list):
        for item in raw_settings:
            if not isinstance(item, dict):
                continue
            job_name = str(item.get("job_name") or "").strip()
            if not job_name:
                continue
            raw_inc = item.get("include")
            inc = str(raw_inc).strip() if raw_inc is not None else ""
            raw_override = item.get("worker_sku_override")
            override = str(raw_override).strip() if raw_override is not None else ""
            start = _timestamp(item.get("start_time"))
            end = _timestamp(item.get("end_time"))
            entry = _RunSetting(
                include=inc or "Y",
                worker_sku_override=override,
                start=start,
                end=end,
            )
            if start is not None and end is not None:
                by_job_exact[job_name].append(entry)
            elif item.get("start_time") is None and item.get("end_time") is None:
                by_job_default[job_name].append(entry)
    elif isinstance(raw_settings, dict):
        for key, value in raw_settings.items():
            if not isinstance(key, str) or not isinstance(value, dict):
                continue
            job_name = key.strip()
            if not job_name:
                continue
            raw_inc = value.get("include")
            inc = str(raw_inc).strip() if raw_inc is not None else ""
            raw_override = value.get("worker_sku_override")
            override = str(raw_override).strip() if raw_override is not None else ""
            by_job_default[job_name].append(
                _RunSetting(
                    include=inc or "Y",
                    worker_sku_override=override,
                )
            )
    return _RunSettingsIndex(
        by_job_exact={k: tuple(v) for k, v in by_job_exact.items()},
        by_job_default={k: tuple(v) for k, v in by_job_default.items()},
    )


def _resolve_vm_vcores(
    sku: str,
    *,
    role: str,
    sku_vcore_cache: dict[str, int | None],
    vm_rate_catalog: dict[str, _VmRateEntry],
    duplicate_vm_skus: frozenset[str],
    catalog_has_rates: bool,
) -> tuple[float | None, str | None]:
    cleaned = sku.strip()
    key = normalize_vm_sku_key(cleaned)
    if not key:
        return None, f"Unmapped {role} VM SKU - auto-excluded"
    if key in duplicate_vm_skus:
        return None, f"Duplicate {role} VM SKU in pricing catalog - auto-excluded"
    entry = vm_rate_catalog.get(key)
    if entry is not None:
        if entry.vcores is None or entry.vcores <= 0:
            return None, f"Unpriced or invalid {role} VM SKU - auto-excluded"
        if catalog_has_rates and (
            entry.payg_hour is None
            or entry.payg_hour <= 0
            or entry.one_year_hour is None
            or entry.one_year_hour <= 0
            or (
                entry.has_three_year
                and (entry.three_year_hour is None or entry.three_year_hour <= 0)
            )
        ):
            return None, f"Unpriced or invalid {role} VM SKU - auto-excluded"
        return entry.vcores, None
    if key in sku_vcore_cache:
        vcores = sku_vcore_cache[key]
    else:
        vcores = lookup_databricks_vm_vcores(cleaned)
        sku_vcore_cache[key] = vcores
    if vcores is None or vcores <= 0:
        return None, f"Unmapped {role} VM SKU - auto-excluded"
    return float(vcores), None


def _evaluate_run_fields(
    fields: _RunFields,
    *,
    sku_vcore_cache: dict[str, int | None],
    vm_rate_catalog: dict[str, _VmRateEntry],
    duplicate_vm_skus: frozenset[str],
    catalog_has_rates: bool,
    run_settings: _RunSettingsIndex,
    assumptions: _Assumptions = _Assumptions(),
) -> _RowEvaluation:
    (
        raw_job_name,
        raw_dbus,
        raw_cost,
        raw_start,
        raw_end,
        raw_sku,
        raw_max_w,
        raw_avg_w,
        _dom,
        raw_source_row,
    ) = fields
    job_name = str(raw_job_name).strip() if raw_job_name is not None else ""
    start = _timestamp(raw_start)
    end = _timestamp(raw_end)
    if (
        start is not None
        and end is not None
        and end < start
        and (_is_relative(raw_end) or _is_time_only(raw_end))
    ):
        end += 1

    setting = run_settings.resolve(job_name, start, end) if job_name else None
    include_flag = (setting.include or "Y") if setting is not None else "Y"
    worker_override = setting.worker_sku_override if setting is not None else ""

    if include_flag == "N":
        return _RowEvaluation(status=STATUS_EXCLUDED_MANUAL)

    if (
        job_name == ""
        and start is None
        and end is None
        and _is_blank(raw_dbus)
        and _is_blank(raw_cost)
    ):
        return _RowEvaluation(status=STATUS_INCOMPLETE)

    average_workers = _number(raw_avg_w, null_as_zero=True)
    maximum_workers = _number(raw_max_w, null_as_zero=True)
    dbus = _number(raw_dbus, null_as_zero=True)
    cost = _number(raw_cost, null_as_zero=True)
    driver_sku = str(raw_sku).strip() if raw_sku is not None else ""
    worker_sku = worker_override or driver_sku

    reasons: list[str] = []
    if not job_name:
        reasons.append("Missing job_name - auto-excluded")
    if include_flag == "DUPLICATE SETTINGS KEY":
        reasons.append("Duplicate RunSettings key - auto-excluded")
    elif include_flag != "Y":
        reasons.append(f"Invalid Include setting ({include_flag}) - auto-excluded")

    driver_vcores, driver_reason = _resolve_vm_vcores(
        driver_sku,
        role="driver",
        sku_vcore_cache=sku_vcore_cache,
        vm_rate_catalog=vm_rate_catalog,
        duplicate_vm_skus=duplicate_vm_skus,
        catalog_has_rates=catalog_has_rates,
    )
    if driver_reason is not None:
        reasons.append(driver_reason)

    if worker_sku != driver_sku:
        worker_vcores, worker_reason = _resolve_vm_vcores(
            worker_sku,
            role="worker",
            sku_vcore_cache=sku_vcore_cache,
            vm_rate_catalog=vm_rate_catalog,
            duplicate_vm_skus=duplicate_vm_skus,
            catalog_has_rates=catalog_has_rates,
        )
        if worker_reason is not None:
            reasons.append(worker_reason)
    else:
        worker_vcores = driver_vcores

    if start is None or end is None or start <= 0:
        reasons.append("Invalid timestamp - auto-excluded")
    elif end <= start:
        reasons.append("Zero/negative duration - auto-excluded")

    if (
        average_workers is None
        or maximum_workers is None
        or average_workers < 0
        or maximum_workers < average_workers
        or maximum_workers != math.floor(maximum_workers)
    ):
        reasons.append("Invalid worker count - auto-excluded")

    if dbus is None or dbus < 0:
        reasons.append("Invalid DBU value - auto-excluded")
    if cost is None or cost < 0:
        reasons.append("Invalid cost_usd value - auto-excluded")

    if reasons:
        source_row = (
            int(raw_source_row)
            if isinstance(raw_source_row, int)
            and not isinstance(raw_source_row, bool)
            and raw_source_row >= 1
            else None
        )
        return _RowEvaluation(
            status=STATUS_EXCLUDED_INVALID,
            excluded_row=ExcludedCapacityRow(
                source_row=source_row,
                asset_name=job_name[:512],
                status=STATUS_EXCLUDED_INVALID,
                reason="; ".join(reasons)[:1000],
                details={
                    "start_time": _detail_value(raw_start),
                    "end_time": _detail_value(raw_end),
                    "driver_node_type": _detail_value(raw_sku),
                    "max_workers": _detail_value(raw_max_w),
                    "avg_workers": _detail_value(raw_avg_w),
                    "dbus": _detail_value(raw_dbus),
                    "cost_usd": _detail_value(raw_cost),
                },
            ),
        )

    assert start is not None and end is not None
    assert average_workers is not None and maximum_workers is not None
    assert dbus is not None
    assert driver_vcores is not None and worker_vcores is not None
    source_hours = (end - start) * 24
    average_cus = (
        driver_vcores + average_workers * worker_vcores
    ) / assumptions.spark_vcores_per_cu
    maximum_cus = (
        driver_vcores + maximum_workers * worker_vcores
    ) / assumptions.spark_vcores_per_cu
    selected_cus = (
        maximum_cus if assumptions.worker_scenario == "maximum" else average_cus
    )
    return _RowEvaluation(
        status=STATUS_INCLUDED,
        run=_Run(
            start=start,
            end=end,
            source_hours=source_hours,
            average_cus=average_cus,
            maximum_cus=maximum_cus,
            selected_cus=selected_cus,
            average_workers=average_workers,
            sku=driver_sku,
            worker_sku=worker_sku,
            dbus=dbus,
        ),
    )


def _pricing_metrics(
    runs: list[_Run],
    pricing: dict[str, JsonValue],
    recommended_cus: int | None,
    peak_cus: int | None,
    reporting_period_hours: float,
    reference_hours_per_month: float = HOURS_PER_MONTH,
    assumptions: _Assumptions = _Assumptions(),
    vm_rate_catalog: dict[str, _VmRateEntry] | None = None,
    *,
    balanced_cus: int | None = None,
    now: datetime | None = None,
) -> dict[str, float | int | str]:
    if not pricing:
        return {
            "pricing_included": "false",
            "pricing_status": "Pricing catalog not supplied",
        }

    controls = _resolve_pricing_controls(pricing, assumptions)
    dbu_cached = _number(
        pricing.get("dbu_selected_unit_rate"), null_as_zero=False
    )
    if (
        controls.dbu_list_unit_rate is not None
        and controls.dbu_discount is not None
        and (controls.recompute_dbu_from_list or dbu_cached is None)
    ):
        dbu_rate: float | None = controls.dbu_list_unit_rate * (
            1.0 - controls.dbu_discount
        )
    else:
        dbu_rate = dbu_cached
    payg_cu_hour = _number(
        pricing.get("fabric_payg_selected_cu_hour"), null_as_zero=False
    )
    payg_cu_month = _number(
        pricing.get("fabric_payg_selected_cu_month"), null_as_zero=False
    )
    one_year_cu_term = _number(
        pricing.get("fabric_1y_selected_cu_term"), null_as_zero=False
    )
    one_year_cu_month = _number(
        pricing.get("fabric_1y_selected_cu_month"), null_as_zero=False
    )
    resolved_catalog = (
        vm_rate_catalog
        if vm_rate_catalog is not None
        else _parse_vm_rate_catalog(pricing, assumptions)[0]
    )

    source_vm_payg = 0.0
    source_vm_one_year = 0.0
    source_vm_three_year = 0.0
    has_all_three_year = True
    unpriced_runs = 0
    unpriced_skus: set[str] = set()
    ri_unavailable_keys = _ri_unavailable_sku_keys(pricing)
    ri_fallback_skus: set[str] = set()
    for run in runs:
        driver_entry = resolved_catalog.get(normalize_vm_sku_key(run.sku))
        effective_worker_sku = run.worker_sku or run.sku
        worker_entry = resolved_catalog.get(
            normalize_vm_sku_key(effective_worker_sku)
        )
        driver_payg = driver_entry.payg_hour if driver_entry is not None else None
        driver_1y = driver_entry.one_year_hour if driver_entry is not None else None
        worker_payg = worker_entry.payg_hour if worker_entry is not None else None
        worker_1y = worker_entry.one_year_hour if worker_entry is not None else None
        if (
            driver_payg is None
            or driver_1y is None
            or worker_payg is None
            or worker_1y is None
        ):
            unpriced_runs += 1
            if driver_payg is None or driver_1y is None:
                unpriced_skus.add(run.sku)
            if worker_payg is None or worker_1y is None:
                unpriced_skus.add(effective_worker_sku)
            has_all_three_year = False
            continue
        for sku in (run.sku, effective_worker_sku):
            if normalize_vm_sku_key(sku) in ri_unavailable_keys:
                ri_fallback_skus.add(sku)
        driver_hours = run.source_hours
        worker_hours = run.source_hours * run.average_workers
        source_vm_payg += driver_hours * driver_payg + worker_hours * worker_payg
        source_vm_one_year += driver_hours * driver_1y + worker_hours * worker_1y
        driver_3y = driver_entry.three_year_hour if driver_entry is not None else None
        worker_3y = worker_entry.three_year_hour if worker_entry is not None else None
        if driver_3y is not None and worker_3y is not None:
            source_vm_three_year += driver_hours * driver_3y + worker_hours * worker_3y
        else:
            has_all_three_year = False

    source_dbu = (
        sum(run.dbus for run in runs) * dbu_rate
        if dbu_rate is not None
        else None
    )
    complete = (
        unpriced_runs == 0
        and source_dbu is not None
        and payg_cu_hour is not None
        and one_year_cu_term is not None
    )
    pricing_basis = controls.pricing_basis
    is_microsoft_list = controls.is_microsoft_list
    # Under Microsoft list, O5/O6 still hold UBS net constants; use dynamic E6/E7
    # (or B6/B7 list meters) so list pricing is always honored.
    if is_microsoft_list:
        list_payg_hour = (
            _number(pricing.get("fabric_payg_list_cu_hour"), null_as_zero=False)
            if controls.recompute_dbu_from_list
            else None
        )
        if list_payg_hour is None:
            list_payg_hour = (
                payg_cu_hour
                if payg_cu_hour is not None
                else _number(
                    pricing.get("fabric_payg_list_cu_hour"), null_as_zero=False
                )
            )
        list_1y_term = (
            _number(pricing.get("fabric_1y_list_cu_term"), null_as_zero=False)
            if controls.recompute_dbu_from_list
            else None
        )
        if list_1y_term is None:
            list_1y_term = (
                one_year_cu_term
                if one_year_cu_term is not None
                else _number(
                    pricing.get("fabric_1y_list_cu_term"), null_as_zero=False
                )
            )
        effective_payg_month = (
            list_payg_hour * reference_hours_per_month
            if list_payg_hour is not None
            else None
        )
        effective_one_year_month = (
            list_1y_term / 12 if list_1y_term is not None else None
        )
    else:
        effective_payg_month = (
            payg_cu_month
            if payg_cu_month is not None
            else (
                payg_cu_hour * reference_hours_per_month
                if payg_cu_hour is not None
                else None
            )
        )
        effective_one_year_month = (
            one_year_cu_month
            if one_year_cu_month is not None
            else (one_year_cu_term / 12 if one_year_cu_term is not None else None)
        )

    metrics: dict[str, float | int | str] = {
        "pricing_included": "true" if complete else "partial",
        "pricing_status": "complete" if complete else "incomplete pricing coverage",
        "pricing_source": str(pricing.get("source") or "Workbook Pricing"),
        "pricing_region": str(pricing.get("region") or ""),
        "pricing_basis": pricing_basis,
        "pricing_currency": "USD",
        "pricing_unmapped_runs": unpriced_runs,
        "pricing_unmapped_skus": ", ".join(sorted(unpriced_skus)),
        "pricing_snapshot_serial": _number(
            pricing.get("pricing_snapshot_serial"), null_as_zero=False
        )
        or 0,
    }
    captured_at = _captured_at(pricing)
    if captured_at is not None:
        freshness = pricing_freshness(captured_at, now=now)
        metrics["pricing_captured_at"] = captured_at.isoformat()
        metrics["pricing_data_age_days"] = freshness.age_days
        if freshness.warning:
            metrics["pricing_freshness_warning"] = freshness.warning
    if ri_fallback_skus:
        # Azure Retail publishes no reservation for these SKUs; their RI cost uses PAYG.
        metrics["pricing_ri_unavailable_skus"] = ", ".join(sorted(ri_fallback_skus))
    if dbu_rate is not None:
        metrics["dbu_selected_unit_rate"] = dbu_rate
    if controls.dbu_list_unit_rate is not None:
        metrics["dbu_list_unit_rate"] = controls.dbu_list_unit_rate
    if controls.dbu_discount is not None:
        metrics["dbu_discount"] = controls.dbu_discount
    if controls.vm_payg_discount is not None:
        metrics["vm_payg_discount"] = controls.vm_payg_discount
    if controls.vm_ri_discount is not None:
        metrics["vm_ri_discount"] = controls.vm_ri_discount
    if source_dbu is not None:
        metrics["source_dbu_cost_observed"] = source_dbu
        metrics["source_vm_payg_cost_observed"] = source_vm_payg
        metrics["source_vm_1y_cost_observed"] = source_vm_one_year
        if has_all_three_year:
            metrics["source_vm_3y_cost_observed"] = source_vm_three_year
        if unpriced_runs == 0:
            metrics["source_total_payg_cost_observed"] = (
                source_dbu + source_vm_payg
            )
            metrics["source_total_1y_cost_observed"] = (
                source_dbu + source_vm_one_year
            )
            if has_all_three_year:
                metrics["source_total_3y_cost_observed"] = (
                    source_dbu + source_vm_three_year
                )
    if effective_payg_month is not None and recommended_cus is not None:
        metrics["fabric_payg_cost_monthly"] = (
            recommended_cus * effective_payg_month
        )
        metrics["fabric_payg_cost_observed"] = (
            recommended_cus
            * effective_payg_month
            * reporting_period_hours
            / reference_hours_per_month
        )
    if effective_one_year_month is not None and recommended_cus is not None:
        metrics["fabric_1y_cost_monthly"] = (
            recommended_cus * effective_one_year_month
        )
        metrics["fabric_1y_cost_observed"] = (
            recommended_cus
            * effective_one_year_month
            * reporting_period_hours
            / reference_hours_per_month
        )
    if effective_payg_month is not None and balanced_cus is not None:
        metrics["fabric_balanced_payg_cost_monthly"] = balanced_cus * effective_payg_month
    if effective_one_year_month is not None and balanced_cus is not None:
        metrics["fabric_balanced_1y_cost_monthly"] = balanced_cus * effective_one_year_month
    if effective_payg_month is not None and peak_cus is not None:
        metrics["fabric_peak_payg_cost_monthly"] = peak_cus * effective_payg_month
        metrics["fabric_peak_payg_cost_observed"] = (
            peak_cus
            * effective_payg_month
            * reporting_period_hours
            / reference_hours_per_month
        )
    if effective_one_year_month is not None and peak_cus is not None:
        metrics["fabric_peak_1y_cost_monthly"] = peak_cus * effective_one_year_month
        metrics["fabric_peak_1y_cost_observed"] = (
            peak_cus
            * effective_one_year_month
            * reporting_period_hours
            / reference_hours_per_month
        )
    if (
        effective_payg_month is not None
        and effective_one_year_month is not None
        and effective_payg_month > 0
    ):
        metrics["fabric_1y_savings_percent"] = (
            1 - effective_one_year_month / effective_payg_month
        ) * 100
    return metrics


def _captured_at(pricing: dict[str, JsonValue]) -> date | None:
    raw = pricing.get("captured_at")
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _ri_unavailable_sku_keys(pricing: dict[str, JsonValue]) -> frozenset[str]:
    raw_vm_rates = pricing.get("vm_rates")
    if not isinstance(raw_vm_rates, dict):
        return frozenset()
    return frozenset(
        normalize_vm_sku_key(sku)
        for sku, raw_rate in raw_vm_rates.items()
        if isinstance(raw_rate, dict) and raw_rate.get("ri_unavailable") is True
    )


def _fields_business_domain(
    raw_job_name: JsonValue,
    raw_domain: JsonValue,
    mappings: dict[str, str],
) -> str:
    job_name = str(raw_job_name or "").strip()
    mapped = mappings.get(job_name)
    if mapped:
        return mapped
    supplied = str(raw_domain or "").strip()
    return supplied or "Unassigned"


def _modeled_interval(
    run: _Run,
    reporting_start: int,
    reporting_end: int,
    assumptions: _Assumptions = _Assumptions(),
) -> tuple[float, float, _Run]:
    modeled_end = run.start + (
        run.source_hours * assumptions.fabric_runtime_ratio
        + assumptions.fabric_idle_minutes / 60
    ) / 24
    return (
        max(run.start, float(reporting_start)),
        min(modeled_end, float(reporting_end)),
        run,
    )


_ISO_FLEX_RE = re.compile(
    r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ Tt](\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"(?:([Zz])|([+-]\d{2}:?\d{2}))?$"
)
_SLASH_DATE_RE = re.compile(
    r"^(\d{1,2})/(\d{1,2})/(\d{4})[ Tt](\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?$"
)


def _timestamp(value: JsonValue) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        numeric = float(value)
        if not math.isfinite(numeric) or numeric < 0:
            return None
        return numeric if numeric >= 1 else _excel_serial(_RELATIVE_EPOCH) + numeric
    text = str(value).strip()
    if not text:
        return None
    if len(text) >= 14 and (" " in text or "T" in text or "t" in text):
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            parsed = (
                parsed.astimezone(UTC)
                if parsed.tzinfo is not None
                else parsed.replace(tzinfo=UTC)
            )
            return _excel_serial(parsed)
        iso_match = _ISO_FLEX_RE.match(text)
        if iso_match is not None:
            yr, mo, dy, hr, mn, sec, frac, _z, tz_off = iso_match.groups()
            iso_norm = (
                f"{int(yr):04d}-{int(mo):02d}-{int(dy):02d}T"
                f"{int(hr):02d}:{int(mn):02d}:{int(sec or 0):02d}"
            )
            if frac:
                iso_norm += f".{frac[:6]}"
            if tz_off:
                iso_norm += tz_off if ":" in tz_off else f"{tz_off[:3]}:{tz_off[3:]}"
            else:
                iso_norm += "+00:00"
            try:
                parsed = datetime.fromisoformat(iso_norm).astimezone(UTC)
                return _excel_serial(parsed)
            except ValueError:
                return None
        slash_match = _SLASH_DATE_RE.match(text)
        if slash_match is not None:
            p1_s, p2_s, yr_s, hr_s, mn_s, sec_s, frac = slash_match.groups()
            p1, p2, yr = int(p1_s), int(p2_s), int(yr_s)
            if p1 > 12 and p2 <= 12:
                mo, dy = p2, p1
            else:
                mo, dy = p1, p2
            try:
                micro = int((frac or "0").ljust(6, "0")[:6])
                parsed = datetime(
                    yr, mo, dy, int(hr_s), int(mn_s), int(sec_s or 0), micro, tzinfo=UTC
                )
                return _excel_serial(parsed)
            except ValueError:
                return None
    parts = text.split(".")
    if len(parts) not in {3, 4} or not all(part.isdigit() for part in parts):
        return None
    days, hours, minutes = (int(part) for part in parts[:3])
    seconds = int(parts[3]) if len(parts) == 4 else 0
    return (
        _excel_serial(_RELATIVE_EPOCH)
        + days
        + hours / 24
        + minutes / 1440
        + seconds / 86400
    )


def _is_relative(value: JsonValue) -> bool:
    if not isinstance(value, str):
        return False
    parts = value.strip().split(".")
    return len(parts) in {3, 4} and all(part.isdigit() for part in parts)


def _is_time_only(value: JsonValue) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    numeric = float(value)
    return math.isfinite(numeric) and 0 <= numeric < 1


def _is_blank(value: JsonValue) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def _detail_value(value: JsonValue) -> float | int | str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int | float):
        return value if math.isfinite(float(value)) else str(value)
    return str(value)[:256]


def _invalid_count_label(count: int) -> str:
    return f"{count} invalid row" if count == 1 else f"{count} invalid rows"


def _number(value: JsonValue, *, null_as_zero: bool) -> float | None:
    if value is None or (
        isinstance(value, str)
        and value.strip().casefold() in {"", "null", "none", "n/a", "na", "-"}
    ):
        return 0.0 if null_as_zero else None
    if isinstance(value, bool):
        return None
    if not isinstance(value, str | int | float):
        return None
    cleaned: str | int | float = (
        value.strip().replace("$", "").replace(",", "")
        if isinstance(value, str)
        else value
    )
    try:
        result = float(cleaned)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _format_sku(tier: int | None) -> str:
    return FABRIC_SKU_CATALOG.sku_label(tier)


def _size_fabric(
    spark_cus: float,
    assumptions: _Assumptions,
    energy_cu: float = 0.0,
    *,
    basis: SizingBasis | None = None,
) -> FabricCapacityFit:
    """Size raw Spark CUs (plus the workbook's non-Spark load) with the Fabric catalog."""
    return size_spark_workload(
        SparkWorkloadDemand(
            spark_vcores=(
                spark_cus * assumptions.spark_vcores_per_cu * assumptions.sizing_headroom
            ),
            vcores_per_cu=assumptions.spark_vcores_per_cu,
            non_spark_cu=assumptions.non_spark_concurrent_cus,
            energy_cu=energy_cu,
            basis=basis or ("base" if assumptions.sizing_basis == "base" else "burst"),
        )
    )


def _union_hours(intervals: list[tuple[float, float]]) -> float:
    valid = sorted((start, end) for start, end in intervals if end > start)
    if not valid:
        return 0.0
    total = 0.0
    current_start, current_end = valid[0]
    for start, end in valid[1:]:
        if start <= current_end:
            current_end = max(current_end, end)
        else:
            total += (current_end - current_start) * 24
            current_start, current_end = start, end
    return total + (current_end - current_start) * 24


def _excel_serial(value: datetime) -> float:
    return (value - _EXCEL_EPOCH).total_seconds() / 86400
