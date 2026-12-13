"""Characterization vectors for Fabric and Databricks capacity sizing.

``tests/fixtures/characterization/capacity-vectors.json`` records the current outputs of
``etl_target_fabric.capacity.model.estimate_capacity`` and of the Databricks workbook
capacity adapter. The fixture is language-neutral (plain JSON numbers and strings) so a
future non-Python port can replay the ``fabric_cases`` and prove parity.

Profile ``counts`` list only non-zero entries; every other key in
``count_keys[profile_kind]`` is zero. ``settings`` and ``input`` hold only overrides of
``default_settings`` and ``default_workflow_input``; a ``null`` input means the analyst
supplied nothing for that workflow.

Run ``python tests/test_capacity_vectors.py`` to regenerate the fixture after an
intentional model change.
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from etl_migration_core.contracts.ir import SourcePlatform
from etl_migration_core.sources.base import SourceCapacityAdapter, SourceDomainCapacityAdapter
from etl_migration_core.sources.defaults import create_default_registry
from etl_target_fabric.capacity.model import (
    COUNT_KEYS,
    INFORMATICA_COUNT_KEYS,
    CapacityPortfolioEstimate,
    CapacitySettings,
    CapacityStaticProfile,
    CapacityWorkflowInput,
    estimate_capacity,
)

ROOT = Path(__file__).parents[1]
VECTORS_PATH = ROOT / "tests" / "fixtures" / "characterization" / "capacity-vectors.json"
REL = 1e-9

JsonDict = dict[str, Any]
WorkbookFactory = Callable[..., Path]


@dataclass(frozen=True)
class _Assessment:
    path: str
    source_platform: SourcePlatform | str
    recommended_target: str
    capacity_profile: CapacityStaticProfile | None
    target_components: tuple[str, ...] = ()


def _load() -> JsonDict:
    if not VECTORS_PATH.exists():  # first run of main()
        return {"fabric_cases": [], "databricks_cases": []}
    return cast(JsonDict, json.loads(VECTORS_PATH.read_text(encoding="utf-8")))


def _platform(value: str) -> SourcePlatform | str:
    try:
        return SourcePlatform(value)
    except ValueError:
        return value


def _profile(spec: JsonDict | None) -> CapacityStaticProfile | None:
    if spec is None:
        return None
    kind = spec.get("profile_kind", "alteryx")
    keys = INFORMATICA_COUNT_KEYS if kind == "informatica" else COUNT_KEYS
    counts = dict.fromkeys(keys, 0)
    counts.update(spec.get("counts", {}))
    return CapacityStaticProfile(
        profile_kind=kind,
        counts=counts,
        heavy_steps=spec.get("heavy_steps", 0),
        notebook_steps=spec.get("notebook_steps", 0),
        pipeline_steps=spec.get("pipeline_steps", 0),
        total_steps=spec.get("total_steps", 0),
        covered_by_linked_mapping=spec.get("covered_by_linked_mapping", False),
    )


def _run_fabric_case(case: JsonDict) -> CapacityPortfolioEstimate:
    assessments = []
    inputs: dict[str, CapacityWorkflowInput] = {}
    for workflow in case["workflows"]:
        path = workflow["path"]
        assessments.append(
            _Assessment(
                path=path,
                source_platform=_platform(workflow["source_platform"]),
                recommended_target=workflow["recommended_target"],
                capacity_profile=_profile(workflow["profile"]),
                target_components=tuple(workflow.get("target_components", [])),
            )
        )
        if workflow.get("input") is not None:
            inputs[path] = CapacityWorkflowInput(workflow_path=path, **workflow["input"])
    return estimate_capacity(assessments, inputs, CapacitySettings(**case.get("settings", {})))


def _fabric_expected(estimate: CapacityPortfolioEstimate) -> JsonDict:
    return {
        "status": estimate.status,
        "workflow_count": estimate.workflow_count,
        "modeled_count": estimate.modeled_count,
        "excluded_count": estimate.excluded_count,
        "unconfirmed_count": estimate.unconfirmed_count,
        "monthly_cu_hours": estimate.monthly_cu_hours,
        "daily_cu_seconds": estimate.daily_cu_seconds,
        "background_cu": estimate.background_cu,
        "autoscale_spark_monthly_cu_hours": estimate.autoscale_spark_monthly_cu_hours,
        "scenarios": [
            {
                "name": scenario.name,
                "required_cu": scenario.required_cu,
                "recommended_sku": scenario.recommended_sku,
                "payg_monthly_usd": scenario.payg_monthly_usd,
                "one_year_ri_monthly_usd": scenario.one_year_ri_monthly_usd,
            }
            for scenario in estimate.scenarios
        ],
        "workflows": [
            {
                "workflow_path": workflow.workflow_path,
                "status": workflow.status,
                "model_basis": workflow.model_basis,
                "cu_seconds_per_run": workflow.cu_seconds_per_run,
                "monthly_cu_hours": workflow.monthly_cu_hours,
            }
            for workflow in estimate.workflows
        ],
    }


def _run_databricks_case(
    case: JsonDict, workbook_factory: WorkbookFactory, directory: Path
) -> JsonDict:
    workbook = workbook_factory(
        directory / f"{case['name']}.xlsx",
        case["rows"],
        include_ubs_pricing=case.get("include_ubs_pricing", False),
    )
    registry = create_default_registry(load_entry_points=True, plugin_errors="raise")
    adapter = registry.get("databricks-workbook")
    detected = registry.detect(workbook, workbook.name)
    package = registry.parse(workbook, detected.match)
    domain = case.get("business_domain")
    if domain is None:
        assert isinstance(adapter, SourceCapacityAdapter)
        estimate = adapter.estimate_source_capacity(package)
    else:
        assert isinstance(adapter, SourceDomainCapacityAdapter)
        estimate = adapter.estimate_source_capacity_for_domain(package, domain, {})
    return {
        "status": estimate.status,
        "modeled_count": estimate.modeled_count,
        "excluded_count": estimate.excluded_count,
        "recommended_sku": estimate.summary_metrics["recommended_sku"],
        "recommendations": [
            {
                "scenario": item.scenario,
                "required_units": item.required_units,
                "unit_label": item.unit_label,
                "recommended_tier": item.recommended_tier,
            }
            for item in estimate.recommendations
        ],
    }


def _assert_matches(actual: object, expected: object, where: str = "$") -> None:
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{where}: expected object, got {actual!r}"
        assert set(actual) == set(expected), f"{where}: keys {sorted(actual)} != {sorted(expected)}"
        for key, value in expected.items():
            _assert_matches(actual[key], value, f"{where}.{key}")
    elif isinstance(expected, list):
        assert isinstance(actual, list), f"{where}: expected array, got {actual!r}"
        assert len(actual) == len(expected), f"{where}: length {len(actual)} != {len(expected)}"
        for index, (item, value) in enumerate(zip(actual, expected, strict=True)):
            _assert_matches(item, value, f"{where}[{index}]")
    elif isinstance(expected, float) and not isinstance(actual, bool):
        assert isinstance(actual, int | float), f"{where}: expected number, got {actual!r}"
        assert actual == pytest.approx(expected, rel=REL), f"{where}: {actual} != {expected}"
    else:
        assert actual == expected, f"{where}: {actual!r} != {expected!r}"


_VECTORS = _load()


def test_vector_defaults_match_the_current_model() -> None:
    assert _VECTORS["model_version"] == CapacitySettings().model_version
    assert _VECTORS["count_keys"] == {
        "alteryx": list(COUNT_KEYS),
        "informatica": list(INFORMATICA_COUNT_KEYS),
    }
    _assert_matches(CapacitySettings().model_dump(mode="json"), _VECTORS["default_settings"])
    _assert_matches(
        CapacityWorkflowInput(workflow_path="x").model_dump(mode="json", exclude={"workflow_path"}),
        _VECTORS["default_workflow_input"],
    )


@pytest.mark.parametrize(
    "case", _VECTORS["fabric_cases"], ids=[case["name"] for case in _VECTORS["fabric_cases"]]
)
def test_fabric_capacity_vector(case: JsonDict) -> None:
    _assert_matches(_fabric_expected(_run_fabric_case(case)), case["expected"])


@pytest.mark.parametrize(
    "case",
    _VECTORS["databricks_cases"],
    ids=[case["name"] for case in _VECTORS["databricks_cases"]],
)
def test_databricks_capacity_vector(
    case: JsonDict,
    tmp_path: Path,
    databricks_workbook_factory: WorkbookFactory,
) -> None:
    _assert_matches(
        _run_databricks_case(case, databricks_workbook_factory, tmp_path), case["expected"]
    )


# ---------------------------------------------------------------------------------------
# Generator (not used by pytest)
# ---------------------------------------------------------------------------------------

_ALTERYX = SourcePlatform.ALTERYX.value
_POWERCENTER = SourcePlatform.INFORMATICA_POWERCENTER.value
_IDMC = SourcePlatform.INFORMATICA_IDMC.value
_WORKBOOK_FOUR = (
    (
        "df_loan_book_report",
        1,
        {
            "source": 11,
            "select": 43,
            "filter": 10,
            "calc": 66,
            "merge": 18,
            "append": 11,
            "group": 3,
            "sort": 13,
            "macro": 1,
        },
    ),
    (
        "df_lopr_position_limits_demo",
        22,
        {
            "source": 21,
            "select": 39,
            "filter": 51,
            "calc": 127,
            "merge": 44,
            "append": 28,
            "group": 3,
            "sort": 18,
            "macro": 3,
        },
    ),
    (
        "df_trace_exception_based_reviews",
        1,
        {
            "source": 4,
            "select": 50,
            "filter": 110,
            "calc": 77,
            "merge": 23,
            "append": 18,
            "group": 29,
            "sort": 21,
            "macro": 1,
        },
    ),
    (
        "df_market_access_quarterly_limit_review",
        34,
        {
            "source": 25,
            "dest": 19,
            "select": 125,
            "filter": 61,
            "calc": 135,
            "merge": 36,
            "merge3": 1,
            "append": 43,
            "group": 36,
            "sort": 14,
            "unique": 47,
            "sample": 1,
            "pivot": 56,
            "macro": 57,
        },
    ),
)


def _workflow(
    path: str,
    target: str,
    counts: dict[str, int] | None,
    *,
    platform: str = _ALTERYX,
    components: tuple[str, ...] = (),
    profile_kind: str = "alteryx",
    input_value: JsonDict | None = None,
    **profile_extra: int | bool,
) -> JsonDict:
    profile: JsonDict | None = None
    if counts is not None:
        profile = {"profile_kind": profile_kind, "counts": counts, **profile_extra}
    return {
        "path": path,
        "source_platform": platform,
        "recommended_target": target,
        "target_components": list(components),
        "profile": profile,
        "input": input_value,
    }


def _fabric_case_definitions() -> list[JsonDict]:
    confirmed_daily = {"confirmed": True}
    return [
        {
            "name": "alteryx_dataflow_unconfirmed_defaults",
            "settings": {},
            "workflows": [_workflow("orders.yxmd", "Dataflow Gen2", {"select": 1, "dest": 1})],
        },
        {
            "name": "alteryx_dataflow_confirmed_hourly",
            "settings": {},
            "workflows": [
                _workflow(
                    "orders_hourly.yxmd",
                    "Dataflow Gen2",
                    {"source": 2, "filter": 3, "calc": 4, "merge": 1, "dest": 1},
                    input_value={
                        "refresh_interval_minutes": 60,
                        "source_rows_per_run": 50_000,
                        "confirmed": True,
                    },
                )
            ],
        },
        {
            "name": "alteryx_dataflow_row_volume_driver_every_15_minutes",
            "settings": {},
            "workflows": [
                _workflow(
                    "events_stream.yxmd",
                    "Dataflow Gen2",
                    {"source": 1, "calc": 2, "group": 1, "dest": 1},
                    heavy_steps=2,
                    input_value={
                        "refresh_interval_minutes": 15,
                        "source_rows_per_run": 50_000_000,
                        "confirmed": True,
                    },
                )
            ],
        },
        {
            "name": "alteryx_workbook_four_workflow_twice_daily",
            "settings": {},
            "workflows": [
                _workflow(
                    name,
                    "Dataflow Gen2",
                    counts,
                    input_value={
                        "refresh_interval_minutes": 720,
                        "source_rows_per_run": rows,
                        "confirmed": True,
                    },
                )
                for name, rows, counts in _WORKBOOK_FOUR
            ],
        },
        {
            "name": "informatica_powercenter_confirmed_mappings",
            "settings": {},
            "workflows": [
                _workflow(
                    "wf_STG_Account_Transaction_Load",
                    "Dataflow Gen2",
                    {"source": 1, "dest": 1, "calc": 1, "database": 1},
                    platform=_POWERCENTER,
                    components=("Dataflow Gen2",),
                    profile_kind="informatica",
                    input_value={"source_rows_per_run": 100_000, **confirmed_daily},
                ),
                _workflow(
                    "wf_STG_Vendor_DocDetails_Load",
                    "Dataflow Gen2",
                    {
                        "source": 2,
                        "dest": 8,
                        "filter": 1,
                        "calc": 11,
                        "lookup": 6,
                        "code": 1,
                        "database": 2,
                    },
                    platform=_POWERCENTER,
                    components=("Dataflow Gen2",),
                    profile_kind="informatica",
                    input_value={"source_rows_per_run": 100_000, **confirmed_daily},
                ),
            ],
        },
        {
            "name": "informatica_exclusions_missing_profile_linked_mapping_and_unsupported",
            "settings": {},
            "workflows": [
                _workflow(
                    "Sales/m_orders",
                    "Dataflow Gen2",
                    {"source": 1, "lookup": 2, "dest": 1},
                    platform=_IDMC,
                    profile_kind="informatica",
                ),
                _workflow(
                    "Sales/mt_orders",
                    "Dataflow Gen2",
                    {"source": 1, "dest": 1},
                    platform=_IDMC,
                    profile_kind="informatica",
                    covered_by_linked_mapping=True,
                ),
                _workflow("m_missing.xml", "Dataflow Gen2", None, platform=_POWERCENTER),
                _workflow("job.dtsx", "Dataflow Gen2", {"source": 1}, platform="ssis"),
                _workflow("legacy.yxmd", "Power BI", {"source": 1}),
            ],
        },
        {
            "name": "alteryx_manual_rework_heuristic",
            "settings": {},
            "workflows": [
                _workflow(
                    "manual.yxmd",
                    "Manual rework",
                    {"source": 3, "spatial": 2, "predictive": 1, "api": 1, "dest": 2},
                    heavy_steps=1,
                ),
                _workflow(
                    "manual_confirmed.yxmd",
                    "Manual rework",
                    {"source": 1, "macro": 4, "other": 3, "dest": 1},
                    input_value={
                        "refresh_interval_minutes": 240,
                        "source_rows_per_run": 250_000,
                        "confirmed": True,
                    },
                ),
            ],
        },
        {
            "name": "alteryx_notebook_capacity_spark",
            "settings": {},
            "workflows": [
                _workflow(
                    "nb.yxmd",
                    "Fabric Notebook",
                    {"predictive": 1},
                    components=("Fabric Notebook",),
                    input_value={
                        "spark_vcores": 16,
                        "notebook_runtime_seconds": 120,
                        "confirmed": True,
                    },
                )
            ],
        },
        {
            "name": "alteryx_notebook_autoscale_spark",
            "settings": {"spark_billing_mode": "autoscale"},
            "workflows": [
                _workflow(
                    "nb_autoscale.yxmd",
                    "Fabric Notebook",
                    {"predictive": 1, "merge": 4},
                    components=("Fabric Notebook",),
                    input_value={
                        "refresh_interval_minutes": 360,
                        "spark_vcores": 32,
                        "notebook_runtime_seconds": 900,
                        "confirmed": True,
                    },
                ),
                _workflow("df_sibling.yxmd", "Dataflow Gen2", {"source": 1, "dest": 1}),
            ],
        },
        {
            "name": "alteryx_mixed_dataflow_notebook_pipeline",
            "settings": {},
            "workflows": [
                _workflow(
                    "mixed.yxmd",
                    "Mixed Fabric solution",
                    {"select": 2, "dest": 1},
                    components=("Dataflow Gen2", "Fabric Notebook", "Fabric Pipeline"),
                    notebook_steps=1,
                    total_steps=4,
                    input_value={
                        "spark_vcores": 8,
                        "notebook_runtime_seconds": 100,
                        "confirmed": True,
                    },
                ),
                _workflow(
                    "mixed_default_components.yxmd",
                    "Mixed Fabric solution",
                    {"source": 2, "merge": 2, "dest": 2},
                    pipeline_steps=2,
                    total_steps=6,
                ),
            ],
        },
        {
            "name": "informatica_pipeline_only_taskflow",
            "settings": {},
            "workflows": [
                _workflow(
                    "Sales/tf_orders",
                    "Fabric Pipeline",
                    {"source": 1, "dest": 1},
                    platform=_IDMC,
                    components=("Fabric Pipeline",),
                    profile_kind="informatica",
                    pipeline_steps=3,
                    total_steps=3,
                    input_value={"refresh_interval_minutes": 30, "confirmed": True},
                )
            ],
        },
        {
            "name": "alteryx_portfolio_24_dataflows_high_overlap",
            "settings": {"peak_concurrency_percent": 50.0, "target_utilization": 0.7},
            "workflows": [
                _workflow(
                    f"df_{index:02d}.yxmd",
                    "Dataflow Gen2",
                    {"source": 2, "merge": 12 if index < 6 else 6, "select": 2, "dest": 1},
                    components=("Dataflow Gen2",),
                    input_value=(
                        {"refresh_interval_minutes": 120, "confirmed": True}
                        if index % 3 == 0
                        else None
                    ),
                )
                for index in range(24)
            ],
        },
        {
            "name": "mixed_portfolio_spark_heavy_capacity_floor",
            "settings": {"capacity_floor_cu": 8, "balance_weight": 0.25},
            "workflows": [
                _workflow(
                    f"wf_{index:02d}.yxmd",
                    "Fabric Notebook" if index < 4 else "Dataflow Gen2",
                    (
                        {"predictive": 1, "merge": 20}
                        if index < 4
                        else {"source": 2, "merge": 8, "select": 2, "dest": 1}
                    ),
                    components=("Fabric Notebook",) if index < 4 else ("Dataflow Gen2",),
                )
                for index in range(12)
            ],
        },
    ]


def _databricks_case_definitions() -> list[JsonDict]:
    overlap_rows: list[dict[str, str | int | float | None]] = [
        {
            "job_name": "orders",
            "start_time": 46000,
            "end_time": 46000 + 1 / 24,
            "dbus": 5,
            "cost_usd": 1,
            "driver_node_type": "Standard_D4ads_v5",
            "max_workers": 2,
            "avg_workers": 1,
            "business_domain": "Sales",
        },
        {
            "job_name": "customers",
            "start_time": 46000 + 0.5 / 24,
            "end_time": 46000 + 2 / 24,
            "dbus": 8,
            "cost_usd": 2,
            "driver_node_type": "Standard_E8ads_v6",
            "max_workers": 3,
            "avg_workers": 2,
            "business_domain": "Finance",
        },
    ]
    burst_rows: list[dict[str, str | int | float | None]] = [
        {
            "job_name": f"batch_{index}",
            "start_time": 46000 + index * 0.25 / 24,
            "end_time": 46000 + (index * 0.25 + 1.5) / 24,
            "dbus": 12 + index,
            "cost_usd": 4 + index,
            "driver_node_type": "Standard_E8ads_v6" if index % 2 else "Standard_D4ads_v5",
            "max_workers": 4 + index,
            "avg_workers": 2 + index,
        }
        for index in range(6)
    ]
    return [
        {"name": "two_overlapping_jobs_full_estate", "rows": overlap_rows},
        {
            "name": "two_overlapping_jobs_sales_domain",
            "rows": overlap_rows,
            "business_domain": "Sales",
        },
        {
            "name": "single_job_with_ubs_pricing_sheet",
            "include_ubs_pricing": True,
            "rows": [
                {
                    "job_name": "orders",
                    "start_time": 46000,
                    "end_time": 46000 + 1 / 24,
                    "dbus": 10,
                    "cost_usd": 3,
                    "driver_node_type": "Standard_E8ads_v6",
                    "max_workers": 3,
                    "avg_workers": 2,
                }
            ],
        },
        {"name": "six_staggered_burst_jobs", "rows": burst_rows},
    ]


def _workbook_factory_outside_pytest() -> WorkbookFactory:
    spec = importlib.util.spec_from_file_location(
        "_characterization_conftest", ROOT / "tests" / "conftest.py"
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("tests/conftest.py is not importable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fixture = module.databricks_workbook_factory
    return cast(WorkbookFactory, getattr(fixture, "__wrapped__", fixture)())


def _build_payload() -> JsonDict:
    fabric_cases = []
    for case in _fabric_case_definitions():
        case["expected"] = _fabric_expected(_run_fabric_case(case))
        fabric_cases.append(case)
    factory = _workbook_factory_outside_pytest()
    databricks_cases = []
    with tempfile.TemporaryDirectory(prefix="capacity-vectors-") as directory:
        for case in _databricks_case_definitions():
            case["expected"] = _run_databricks_case(case, factory, Path(directory))
            databricks_cases.append(case)
    return {
        "schema_version": 1,
        "model_version": CapacitySettings().model_version,
        "notes": [
            "Generated by tests/test_capacity_vectors.py main(); compare floats with rel=1e-9.",
            "Profile counts list non-zero entries only; omitted keys of "
            "count_keys[profile_kind] are 0.",
            "settings/input hold overrides of default_settings/default_workflow_input; "
            "input null means no analyst input.",
            "databricks_cases rows are Databricks inventory workbook rows "
            "(Excel serial timestamps).",
        ],
        "count_keys": {"alteryx": list(COUNT_KEYS), "informatica": list(INFORMATICA_COUNT_KEYS)},
        "default_settings": CapacitySettings().model_dump(mode="json"),
        "default_workflow_input": CapacityWorkflowInput(workflow_path="x").model_dump(
            mode="json", exclude={"workflow_path"}
        ),
        "fabric_cases": fabric_cases,
        "databricks_cases": databricks_cases,
    }


def main() -> int:
    """Refresh the fixture after an intentional capacity-model change. Not used by pytest."""
    payload = _build_payload()
    VECTORS_PATH.parent.mkdir(parents=True, exist_ok=True)
    VECTORS_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(
        f"wrote {VECTORS_PATH} fabric={len(payload['fabric_cases'])} "
        f"databricks={len(payload['databricks_cases'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
