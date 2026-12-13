"""Isolation and capacity contracts for the Databricks source plugin."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from pydantic import JsonValue

from etl_migration_core.sources.base import (
    SourceCapacityAdapter,
    SourceDomainCapacityAdapter,
)
from etl_migration_core.sources.defaults import create_default_registry
from etl_source_databricks import adapter as databricks_adapter
from etl_source_databricks.adapter import DatabricksWorkbookAdapter
from etl_source_databricks.capacity import _modeled_interval, _Run, _timeline_metrics
from etl_source_databricks.capacity import estimate_capacity as estimate_databricks_capacity


def _rewrite_workbook(path: Path, replacements: dict[str, dict[str, str]]) -> None:
    with ZipFile(path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    for name, changes in replacements.items():
        content = members[name].decode()
        for old, new in changes.items():
            content = content.replace(old, new)
        members[name] = content.encode()
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)


@pytest.mark.parametrize("sheet_name", ["Sheet1", "Production Telemetry", "Run & Cost"])
def test_databricks_inventory_accepts_any_sheet_name(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
    sheet_name: str,
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "custom-sheet.xlsx",
        [{"job_name": "orders", "business_domain": "Sales"}],
        sheet_name=sheet_name,
    )
    registry = create_default_registry(load_entry_points=True, plugin_errors="raise")
    detected = registry.detect(workbook, workbook.name)
    package = registry.parse(workbook, detected.match)

    contract = package.metadata["inventory_contract"]
    assert isinstance(contract, dict)
    assert contract["sheet"] == sheet_name
    assert package.assets[0].native_id == "orders"
    assert package.assets[0].metadata["business_domain"] == "Sales"
    location = package.assets[0].source_location
    assert location is not None
    assert location.object_path == f"{sheet_name}!orders"


def test_databricks_inventory_skips_non_inventory_sheets(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "multiple-sheets.xlsx",
        [{"job_name": "orders"}],
        sheet_name="Telemetry",
        include_ubs_pricing=True,
    )
    _rewrite_workbook(
        workbook,
        {
            "xl/workbook.xml": {
                '<sheet name="Telemetry" sheetId="1" r:id="rId1"/>'
                '<sheet name="UBS Pricing" sheetId="2" r:id="rId2"/>':
                '<sheet name="Job Inputs2" sheetId="2" r:id="rId2"/>'
                '<sheet name="Telemetry" sheetId="1" r:id="rId1"/>'
            }
        },
    )
    registry = create_default_registry(load_entry_points=True, plugin_errors="raise")
    detected = registry.detect(workbook, workbook.name)
    package = registry.parse(workbook, detected.match)

    contract = package.metadata["inventory_contract"]
    assert isinstance(contract, dict)
    assert contract["sheet"] == "Telemetry"
    assert package.assets[0].native_id == "orders"


@pytest.mark.parametrize("sheet_name", ["Sheet1", "Job Inputs2"])
def test_databricks_inventory_still_rejects_invalid_headers(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
    sheet_name: str,
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "invalid-columns.xlsx",
        [{"job_name": "orders"}],
        sheet_name=sheet_name,
    )
    _rewrite_workbook(
        workbook,
        {"xl/worksheets/sheet1.xml": {"<t>job_name</t>": "<t>wrong_column</t>"}},
    )
    adapter = DatabricksWorkbookAdapter()

    assert adapter.probe(workbook, workbook.name) is None


def test_databricks_inventory_rejects_xml_dtd_and_entities(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "dtd.xlsx",
        [{"job_name": "orders"}],
    )
    _rewrite_workbook(
        workbook,
        {
            "xl/worksheets/sheet1.xml": {
                "<worksheet ": '<!DOCTYPE worksheet [<!ENTITY x "boom">]><worksheet '
            }
        },
    )
    adapter = DatabricksWorkbookAdapter()

    assert adapter.probe(workbook, workbook.name) is None


def test_databricks_inventory_supports_cells_without_r_attribute(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    import re

    workbook = databricks_workbook_factory(
        tmp_path / "no-cell-refs.xlsx",
        [
            {
                "job_name": "orders",
                "dbus": 2.5,
                "cost_usd": 0.75,
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "max_driver_cpu_usage": 10,
                "avg_driver_cpu_usage": 5,
                "max_driver_mem_usage": 20,
                "max_driver_mem_swap": 0,
                "driver_net_write": 100,
                "driver_net_read": 200,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 2,
                "avg_workers": 1,
                "max_cpu_usage": 15,
                "avg_cpu_usage": 8,
                "max_worker_mem_usage": 25,
                "max_worker_mem_swap": 0,
                "worker_net_write": 300,
                "worker_net_read": 400,
            }
        ],
        sheet_name="Sequential Cells",
    )
    with ZipFile(workbook) as archive:
        sheet_xml = archive.read("xl/worksheets/sheet1.xml").decode()
    stripped = re.sub(r' r="[A-Z]+[0-9]+"', "", sheet_xml)
    _rewrite_workbook(workbook, {"xl/worksheets/sheet1.xml": {sheet_xml: stripped}})

    registry = create_default_registry(load_entry_points=True, plugin_errors="raise")
    detected = registry.detect(workbook, workbook.name)
    package = registry.parse(workbook, detected.match)
    assert isinstance(detected.adapter, SourceCapacityAdapter)
    estimate = detected.adapter.estimate_source_capacity(package)
    assert package.assets[0].native_id == "orders"
    assert estimate.modeled_count == 1
    assert estimate.excluded_count == 0


def test_databricks_stream_enforces_actual_decompressed_size_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "stream-limit.xlsx",
        [{"job_name": "orders"}],
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    monkeypatch.setattr(databricks_adapter, "MAX_STREAMED_XML_BYTES", 200)
    with pytest.raises(ValueError, match="exceeds the parser limit"):
        adapter.parse(workbook, match)


def test_databricks_capacity_falls_back_when_vm_vcores_is_zero(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "zero-vcore.xlsx",
        [
            {
                "job_name": "orders",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 2,
                "avg_workers": 1,
            }
        ],
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    capacity = package.metadata["databricks_capacity"]
    assert isinstance(capacity, dict)
    mutated = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {
                    **capacity,
                    "vm_vcores": {"Standard_D4ads_v5": 0},
                },
            }
        }
    )
    estimate = adapter.estimate_source_capacity(mutated)
    assert estimate.modeled_count == 1
    assert estimate.summary_metrics["peak_average_allocation_cus"] == 4.0


def test_databricks_inventory_preserves_legacy_sheet_preference(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "two-inventories.xlsx",
        [{"job_name": "custom-job"}],
        sheet_name="Telemetry",
        include_ubs_pricing=True,
    )
    with ZipFile(workbook) as archive:
        inventory = archive.read("xl/worksheets/sheet1.xml").decode()
        pricing = archive.read("xl/worksheets/sheet2.xml").decode()
    _rewrite_workbook(
        workbook,
        {
            "xl/workbook.xml": {'name="UBS Pricing"': 'name="Job Inputs"'},
            "xl/worksheets/sheet2.xml": {
                pricing: inventory.replace("custom-job", "legacy-job")
            },
        },
    )
    registry = create_default_registry(load_entry_points=True, plugin_errors="raise")
    detected = registry.detect(workbook, workbook.name)
    package = registry.parse(workbook, detected.match)

    assert len(package.assets) == 1
    assert package.assets[0].native_id == "legacy-job"
    assert package.assets[0].folder == "Job Inputs"


def test_databricks_adapter_loads_only_from_entry_point() -> None:
    builtins = create_default_registry(load_entry_points=False)
    assert builtins.get("databricks-workbook") is None

    installed = create_default_registry(load_entry_points=True, plugin_errors="raise")
    adapter = installed.get("databricks-workbook")
    assert adapter is not None
    assert adapter.platform == "databricks"
    assert installed.origin_of(adapter.adapter_id) == "plugin:databricks"


def test_databricks_inventory_streams_more_than_ten_thousand_rows(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "large-inventory.xlsx",
        [
            {
                "job_name": "orders",
                "start_time": 46000 + index / 1440,
                "end_time": 46000 + (index + 2) / 1440,
                "driver_node_type": "Standard_D4ads_v5",
                "max_driver_cpu_usage": index,
            }
            for index in range(10_001)
        ],
        sheet_name="Large Telemetry",
    )
    registry = create_default_registry(load_entry_points=True, plugin_errors="raise")
    detected = registry.detect(workbook, workbook.name)
    package = registry.parse(workbook, detected.match)
    metadata = package.assets[0].metadata["databricks_inventory"]
    assert isinstance(metadata, dict)
    assert metadata["run_count"] == 10_001
    assert metadata["row_numbers"] == list(range(2, 10_003))
    metrics = metadata["metrics"]
    assert isinstance(metrics, dict)
    assert metrics["max_driver_cpu_usage"] == {
        "minimum": 0,
        "maximum": 10_000,
        "average": 5000,
    }


@pytest.mark.parametrize("count", [3, 4])
def test_databricks_inventory_enforces_exact_row_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    databricks_workbook_factory: Callable[..., Path],
    count: int,
) -> None:
    monkeypatch.setattr(databricks_adapter, "MAX_INVENTORY_ROWS", 3)
    workbook = databricks_workbook_factory(
        tmp_path / "boundary.xlsx",
        [{"job_name": "orders"} for _ in range(count)] + [{}],
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    if count == 4:
        with pytest.raises(ValueError, match="exceeds 3 data rows"):
            adapter.parse(workbook, match)
    else:
        assert len(adapter.parse(workbook, match).assets) == 1


def test_databricks_capacity_reads_legacy_and_compact_runs_identically(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "encoding.xlsx",
        [{
            "job_name": "orders",
            "start_time": 46000,
            "end_time": 46000.05,
            "driver_node_type": "Standard_D4ads_v5",
            "max_workers": 2,
            "avg_workers": 1.5,
            "business_domain": "Sales",
        }],
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    compact = adapter.parse(workbook, match)
    capacity = compact.metadata["databricks_capacity"]
    assert isinstance(capacity, dict)
    raw_columns, raw_runs = capacity["run_columns"], capacity["runs"]
    assert isinstance(raw_columns, list) and isinstance(raw_runs, list)
    columns = [str(column) for column in raw_columns]
    legacy_runs: list[JsonValue] = []
    for row in raw_runs:
        assert isinstance(row, list)
        legacy_runs.append(dict(zip(columns, row, strict=True)))
    legacy_metadata = {
        **compact.metadata,
        "databricks_capacity": {**capacity, "runs": legacy_runs},
    }
    legacy = compact.model_copy(update={"metadata": legacy_metadata})
    assert adapter.estimate_source_capacity(compact) == adapter.estimate_source_capacity(legacy)
    assert adapter.estimate_source_capacity_for_domain(
        compact, "Sales", {}
    ) == adapter.estimate_source_capacity_for_domain(legacy, "Sales", {})


@pytest.mark.parametrize(
    "intervals",
    [
        [(0.1, 0.3, 2, 4), (0.3, 0.4, 3, 6)],
        [(0.2, 0.8, 4, 8), (0.4, 1.5, 6, 10), (0.8, 1.8, 2, 6)],
        [(0.01, 2.9, 1.5, 3), (0.5, 0.8, 2.5, 4), (2.9, 2.99, 3, 6)],
    ],
)
def test_databricks_sweep_matches_exact_overlap_and_rolling_windows(
    intervals: list[tuple[float, float, float, float]],
) -> None:
    runs = [
        _Run(
            start=46000 + start, end=46000 + end,
            source_hours=(end - start) * 24,
            average_cus=average, maximum_cus=maximum,
            selected_cus=average, average_workers=0, sku="Standard_D4ads_v5", dbus=0,
        )
        for start, end, average, maximum in intervals
    ]
    modeled = [_modeled_interval(run, 46000, 46003) for run in runs]
    boundaries = {46000.0, 46003.0, *(start for start, _, _ in modeled),
                  *(end for _, end, _ in modeled)}
    points = boundaries | {point - 1 for point in boundaries}
    expected = (
        max(sum(run.average_cus for start, end, run in modeled if start <= point < end)
            for point in boundaries),
        max(sum(run.maximum_cus for start, end, run in modeled if start <= point < end)
            for point in boundaries),
        sum(run.selected_cus * (end - start) * 24 for start, end, run in modeled),
        max(sum(max(0, min(end, point + 1) - max(start, point)) * 24 * run.selected_cus
                for start, end, run in modeled) for point in points),
    )
    assert _timeline_metrics(runs, 46000, 46003) == pytest.approx(expected)


def test_databricks_capacity_matches_observed_overlap_model(
    tmp_path: Path,
    databricks_workbook_factory: Callable[
        [Path, list[dict[str, str | int | float | None]]],
        Path,
    ],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "databricks.xlsx",
        [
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
        ],
    )
    registry = create_default_registry(load_entry_points=True, plugin_errors="raise")
    adapter = registry.get("databricks-workbook")
    assert isinstance(adapter, SourceCapacityAdapter)
    detected = registry.detect(workbook, workbook.name)
    package = registry.parse(workbook, detected.match)
    assert {
        asset.native_id: asset.metadata["business_domain"]
        for asset in package.assets
    } == {"orders": "Sales", "customers": "Finance"}

    estimate = adapter.estimate_source_capacity(package)

    assert estimate.status == "provisional"
    assert estimate.modeled_count == 2
    assert estimate.excluded_count == 0
    assert estimate.summary_metrics["peak_average_allocation_cus"] == 16
    assert estimate.summary_metrics["recommended_sku"] == "F4"
    assert {
        item.scenario: item.recommended_tier
        for item in estimate.recommendations
    } == {
        "Optimized": "F4",
        "Balance": "F8",
        "Peak": "F8",
    }
    # ADR-003: required CUs are burst-adjusted base CUs (vCores / 6 above 20 vCores), not
    # raw Spark CUs; the raw peak (16 CUs = 32 vCores) moves to peak_spark_cus.
    assert estimate.summary_metrics["peak_spark_cus"] == 16
    assert estimate.summary_metrics["optimized_required_cus"] == pytest.approx(24 / 6)
    assert estimate.summary_metrics["peak_required_cus"] == pytest.approx(32 / 6)
    assert isinstance(adapter, SourceDomainCapacityAdapter)
    sales = adapter.estimate_source_capacity_for_domain(package, "Sales", {})
    finance = adapter.estimate_source_capacity_for_domain(package, "Finance", {})
    assert sales.modeled_count == 1
    assert sales.summary_metrics["recommended_sku"] == "F2"
    assert finance.modeled_count == 1
    assert finance.summary_metrics["recommended_sku"] == "F4"


def test_databricks_capacity_uses_excel_ubs_pricing(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "priced-databricks.xlsx",
        [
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
        include_ubs_pricing=True,
    )
    registry = create_default_registry(load_entry_points=True, plugin_errors="raise")
    adapter = registry.get("databricks-workbook")
    assert isinstance(adapter, SourceCapacityAdapter)
    detected = registry.detect(workbook, workbook.name)
    package = registry.parse(workbook, detected.match)

    estimate = adapter.estimate_source_capacity(package)
    metrics = estimate.summary_metrics

    assert metrics["pricing_included"] == "true"
    assert metrics["fabric_idle_minutes_per_run"] == pytest.approx(0.0)
    assert metrics["observed_spark_cu_hours"] == pytest.approx(12.0)
    assert metrics["pricing_source"] == "Excel UBS Pricing"
    assert metrics["pricing_region"] == "westeurope"
    assert metrics["pricing_basis"] == "UBS net"
    assert metrics["source_dbu_cost_observed"] == pytest.approx(1.5)
    assert metrics["source_vm_payg_cost_observed"] == pytest.approx(1.5)
    assert metrics["source_vm_1y_cost_observed"] == pytest.approx(0.9)
    assert metrics["source_total_payg_cost_observed"] == pytest.approx(3.0)
    assert metrics["source_total_1y_cost_observed"] == pytest.approx(2.4)
    assert metrics["source_vm_3y_cost_observed"] == pytest.approx(0.6)
    assert metrics["source_total_3y_cost_observed"] == pytest.approx(2.1)
    assert metrics["fabric_payg_cost_monthly"] == pytest.approx(382)
    assert metrics["fabric_1y_cost_monthly"] == pytest.approx(200)


def test_databricks_capacity_excludes_invalid_rows_and_ignores_incomplete_rows(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "invalid-rows.xlsx",
        [
            {
                "job_name": "orders",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 3,
                "avg_workers": 2,
            },
            # Incomplete row: no job_name, timestamps, dbus, or cost_usd -> ignored
            {
                "driver_node_type": "Standard_E8ads_v6",
            },
            # Missing job_name with usage data -> auto-excluded
            {
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 5,
                "cost_usd": 1,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 2,
                "avg_workers": 1,
            },
            # Unmapped VM SKU while UBS Pricing is present -> auto-excluded
            {
                "job_name": "bad_sku",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 99,
                "cost_usd": 99,
                "driver_node_type": "Standard_D999_fake",
                "max_workers": 2,
                "avg_workers": 1,
            },
            # Unparseable & date-only timestamps -> auto-excluded
            {
                "job_name": "bad_ts",
                "start_time": "not-a-timestamp",
                "end_time": "2026-09-15",
                "dbus": 4,
                "cost_usd": 1,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 1,
                "avg_workers": 1,
            },
            # Zero duration -> auto-excluded
            {
                "job_name": "zero_dur",
                "start_time": "2026-09-15 01:00:00",
                "end_time": "2026-09-15 01:00:00",
                "dbus": 4,
                "cost_usd": 1,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 1,
                "avg_workers": 1,
            },
            # Negative duration on full dated timestamps -> auto-excluded (no +24h rollover)
            {
                "job_name": "neg_dur",
                "start_time": "2026-09-15 10:00:00",
                "end_time": "2026-09-15 09:00:00",
                "dbus": 4,
                "cost_usd": 1,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 1,
                "avg_workers": 1,
            },
            # Non-integer max_workers and avg_workers > max_workers -> auto-excluded
            {
                "job_name": "bad_workers",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 4,
                "cost_usd": 1,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 2.5,
                "avg_workers": 3,
            },
            # Negative dbus and cost_usd -> auto-excluded
            {
                "job_name": "neg_usage",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": -1,
                "cost_usd": -0.5,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 1,
                "avg_workers": 1,
            },
        ],
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    estimate = adapter.estimate_source_capacity(package)
    metrics = estimate.summary_metrics

    assert estimate.status == "provisional"
    assert estimate.modeled_count == 1
    assert estimate.excluded_count == 7
    assert estimate.asset_count == 8
    assert metrics["invalid_runs"] == 7
    assert metrics["incomplete_runs"] == 1
    assert metrics["manually_excluded_runs"] == 0
    assert metrics["status_detail"] == "PROVISIONAL (7 invalid rows auto-excluded)"
    assert metrics["confidence_warning"] == "WARNING: 7 invalid rows auto-excluded"
    # Invalid rows contribute zero DBUs and cost, and do not degrade pricing coverage.
    assert metrics["pricing_included"] == "true"
    assert metrics["reported_dbus"] == pytest.approx(10.0)
    assert metrics["source_total_1y_cost_observed"] == pytest.approx(2.4)
    assert metrics["source_total_3y_cost_observed"] == pytest.approx(2.1)

    by_row = {
        row.source_row: row
        for row in estimate.excluded_rows
        if row.source_row is not None
    }
    assert sorted(by_row) == [4, 5, 6, 7, 8, 9, 10]
    assert "Missing job_name - auto-excluded" in by_row[4].reason
    assert "Unmapped driver VM SKU - auto-excluded" in by_row[5].reason
    assert "Invalid timestamp - auto-excluded" in by_row[6].reason
    assert "Zero/negative duration - auto-excluded" in by_row[7].reason
    assert "Zero/negative duration - auto-excluded" in by_row[8].reason
    assert "Invalid worker count - auto-excluded" in by_row[9].reason
    assert "Invalid DBU value - auto-excluded" in by_row[10].reason
    assert "Invalid cost_usd value - auto-excluded" in by_row[10].reason


def test_databricks_capacity_supports_null_placeholders_and_midnight_rollover(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "relative-and-nulls.xlsx",
        [
            {
                "job_name": "rel_midnight",
                "start_time": "0.23.30",
                "end_time": "0.00.30",
                "dbus": "null",
                "cost_usd": "N/A",
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": "none",
                "avg_workers": "na",
            },
            {
                "job_name": "serial_midnight",
                "start_time": 0.95,
                "end_time": 0.05,
                "dbus": 2,
                "cost_usd": 0.6,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 2,
                "avg_workers": 1,
            },
            {
                "job_name": "negative_serial",
                "start_time": -1.5,
                "end_time": 46000,
                "dbus": 1,
                "cost_usd": 0.3,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 1,
                "avg_workers": 1,
            },
        ],
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    estimate = adapter.estimate_source_capacity(adapter.parse(workbook, match))

    assert estimate.modeled_count == 2
    assert estimate.excluded_count == 1
    assert estimate.excluded_rows[0].asset_name == "negative_serial"
    assert "Invalid timestamp - auto-excluded" in estimate.excluded_rows[0].reason


def test_databricks_capacity_honors_run_settings_and_blocks_when_no_valid_runs(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "run-settings.xlsx",
        [
            {
                "job_name": "excluded_job",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 2,
                "avg_workers": 1,
            },
            {
                "job_name": "dup_setting_job",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 2,
                "avg_workers": 1,
            },
            {
                "job_name": "bad_worker_override",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 2,
                "avg_workers": 1,
            },
        ],
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    capacity = package.metadata["databricks_capacity"]
    assert isinstance(capacity, dict)
    mutated = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {
                    **capacity,
                    "run_settings": {
                        "excluded_job": {"include": "N", "worker_sku_override": ""},
                        "dup_setting_job": {
                            "include": "DUPLICATE SETTINGS KEY",
                            "worker_sku_override": "",
                        },
                        "bad_worker_override": {
                            "include": "Y",
                            "worker_sku_override": "Standard_Unknown_v9",
                        },
                    },
                },
            }
        }
    )
    estimate = adapter.estimate_source_capacity(mutated)
    assert estimate.status == "blocked"
    assert estimate.modeled_count == 0
    assert estimate.excluded_count == 3
    assert estimate.summary_metrics["manually_excluded_runs"] == 1
    assert estimate.summary_metrics["invalid_runs"] == 2
    assert estimate.summary_metrics["status_detail"] == "BLOCKED - no valid runs"
    reasons_by_job = {row.asset_name: row.reason for row in estimate.excluded_rows}
    assert "Duplicate RunSettings key - auto-excluded" in reasons_by_job["dup_setting_job"]
    assert "Unmapped worker VM SKU - auto-excluded" in reasons_by_job["bad_worker_override"]


def test_databricks_capacity_validates_duplicate_and_unpriced_vm_skus_and_caps_details(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    rows: list[dict[str, str | int | float | None]] = [
        {
            "job_name": "valid_job",
            "start_time": 46000,
            "end_time": 46000 + 1 / 24,
            "dbus": 5,
            "cost_usd": 1,
            "driver_node_type": "Standard_E8ads_v6",
            "max_workers": 2,
            "avg_workers": 1,
        },
        {
            "job_name": "dup_sku_job",
            "start_time": 46000,
            "end_time": 46000 + 1 / 24,
            "dbus": 5,
            "cost_usd": 1,
            "driver_node_type": "Standard_Dup_v5",
            "max_workers": 2,
            "avg_workers": 1,
        },
        {
            "job_name": "zero_rate_job",
            "start_time": 46000,
            "end_time": 46000 + 1 / 24,
            "dbus": 5,
            "cost_usd": 1,
            "driver_node_type": "Standard_ZeroRate_v5",
            "max_workers": 2,
            "avg_workers": 1,
        },
    ]
    rows.extend(
        {
            "job_name": f"bad_{index}",
            "start_time": "invalid",
            "end_time": "invalid",
            "driver_node_type": "Standard_E8ads_v6",
        }
        for index in range(255)
    )
    workbook = databricks_workbook_factory(
        tmp_path / "catalog-and-cap.xlsx",
        rows,
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    capacity = package.metadata["databricks_capacity"]
    assert isinstance(capacity, dict)
    pricing = capacity["ubs_pricing"]
    assert isinstance(pricing, dict)
    vm_rates = pricing["vm_rates"]
    assert isinstance(vm_rates, dict)
    mutated = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {
                    **capacity,
                    "ubs_pricing": {
                        **pricing,
                        "duplicate_vm_skus": ["Standard_Dup_v5"],
                        "vm_rates": {
                            **vm_rates,
                            "Standard_Dup_v5": {
                                "vcores": 8,
                                "payg_hour": 0.5,
                                "one_year_hour": 0.3,
                                "three_year_hour": 0.2,
                            },
                            "Standard_ZeroRate_v5": {
                                "vcores": 8,
                                "payg_hour": 0.5,
                                "one_year_hour": 0.0,
                                "three_year_hour": 0.2,
                            },
                        },
                    },
                },
            }
        }
    )
    estimate = adapter.estimate_source_capacity(mutated)
    assert estimate.modeled_count == 1
    assert estimate.excluded_count == 257
    assert len(estimate.excluded_rows) == 250
    assert estimate.summary_metrics["excluded_rows_truncated"] == "true"
    assert estimate.summary_metrics["pricing_included"] == "true"
    by_name = {row.asset_name: row.reason for row in estimate.excluded_rows[:2]}
    assert "Duplicate driver VM SKU" in by_name["dup_sku_job"]
    assert "Unpriced or invalid driver VM SKU" in by_name["zero_rate_job"]


def test_databricks_capacity_sizes_mapped_skus_when_formula_rates_uncached(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "uncached-rates.xlsx",
        [
            {
                "job_name": "valid_job",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 5,
                "cost_usd": 1,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 2,
                "avg_workers": 1,
            },
            {
                "job_name": "unmapped_job",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 5,
                "cost_usd": 1,
                "driver_node_type": "Standard_NotInCatalog_v9",
                "max_workers": 2,
                "avg_workers": 1,
            },
        ],
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    capacity = package.metadata["databricks_capacity"]
    assert isinstance(capacity, dict)
    pricing = capacity["ubs_pricing"]
    assert isinstance(pricing, dict)
    mutated = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {
                    **capacity,
                    "ubs_pricing": {
                        **pricing,
                        "vm_rates": {
                            "Standard_E8ads_v6": {
                                "vcores": 8,
                                "payg_hour": None,
                                "one_year_hour": None,
                                "three_year_hour": None,
                            }
                        },
                    },
                },
            }
        }
    )
    estimate = adapter.estimate_source_capacity(mutated)
    assert estimate.modeled_count == 1
    assert estimate.excluded_count == 1
    assert estimate.excluded_rows[0].asset_name == "unmapped_job"
    assert "Unmapped driver VM SKU" in estimate.excluded_rows[0].reason
    assert estimate.summary_metrics["pricing_included"] == "partial"


def test_databricks_vm_catalog_covers_official_families_legacy_v2_constrained_and_case(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "vm-catalog-coverage.xlsx",
        [
            # Legacy Dv2 (4 vCPUs, not 12!)
            {
                "job_name": "legacy_d12_v2",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "driver_node_type": "Standard_D12_v2",
                "max_workers": 0,
                "avg_workers": 0,
            },
            # Constrained-vCPU SKU (8 active vCPUs, not 16!)
            {
                "job_name": "constrained_e16_8",
                "start_time": 46000 + 2 / 24,
                "end_time": 46000 + 3 / 24,
                "driver_node_type": "Standard_E16-8ds_v5",
                "max_workers": 0,
                "avg_workers": 0,
            },
            # F-series (missing from 262-row UBS Pricing) with mixed case
            {
                "job_name": "compute_f8s_v2",
                "start_time": 46000 + 4 / 24,
                "end_time": 46000 + 5 / 24,
                "driver_node_type": "standard_f8s_v2",
                "max_workers": 0,
                "avg_workers": 0,
            },
            # L-series v2, D-series v6, E-series v6 (missing from 262-row UBS Pricing)
            {
                "job_name": "storage_l16s_v2",
                "start_time": 46000 + 6 / 24,
                "end_time": 46000 + 7 / 24,
                "driver_node_type": "Standard_L16s_v2",
                "max_workers": 0,
                "avg_workers": 0,
            },
            {
                "job_name": "gen_d8ads_v6",
                "start_time": 46000 + 8 / 24,
                "end_time": 46000 + 9 / 24,
                "driver_node_type": "Standard_D8ads_v6",
                "max_workers": 0,
                "avg_workers": 0,
            },
            {
                "job_name": "mem_e16ads_v6",
                "start_time": 46000 + 10 / 24,
                "end_time": 46000 + 11 / 24,
                "driver_node_type": "Standard_E16ads_v6",
                "max_workers": 0,
                "avg_workers": 0,
            },
            # Bogus / non-existent VM SKUs must still be auto-excluded even without UBS Pricing
            {
                "job_name": "bogus_sku",
                "start_time": 46000 + 12 / 24,
                "end_time": 46000 + 13 / 24,
                "driver_node_type": "Standard_D999_fake",
                "max_workers": 0,
                "avg_workers": 0,
            },
            {
                "job_name": "invalid_constrained",
                "start_time": 46000 + 14 / 24,
                "end_time": 46000 + 15 / 24,
                "driver_node_type": "Standard_E16-32ds_v5",
                "max_workers": 0,
                "avg_workers": 0,
            },
        ],
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    estimate = adapter.estimate_source_capacity(adapter.parse(workbook, match))

    assert estimate.modeled_count == 6
    assert estimate.excluded_count == 2
    assert estimate.summary_metrics["vm_mapping_method"] == "builtin_databricks_vm_catalog"
    # Largest single run is 16 vCPUs -> 8.0 CUs (L16s_v2 / E16ads_v6);
    # D12_v2 is 4 vCPUs (2 CUs) and E16-8ds_v5 is 8 vCPUs (4 CUs).
    assert estimate.summary_metrics["peak_average_allocation_cus"] == 8.0
    excluded_names = {row.asset_name for row in estimate.excluded_rows}
    assert excluded_names == {"bogus_sku", "invalid_constrained"}


def test_databricks_capacity_matches_ubs_pricing_case_insensitively_and_sizes_unpriced_valid_skus(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "case-and-unpriced-valid.xlsx",
        [
            # Lowercase match against UBS Pricing's Standard_E8ads_v6
            {
                "job_name": "priced_lower",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "standard_e8ads_v6",
                "max_workers": 2,
                "avg_workers": 1,
            },
            # Azure pricing short display format ("E8ads v6") matches Standard_E8ads_v6
            {
                "job_name": "priced_short_display",
                "start_time": 46000 + 1 / 24,
                "end_time": 46000 + 2 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "E8ads v6",
                "max_workers": 2,
                "avg_workers": 1,
            },
            # Valid F-series SKU not in UBS Pricing -> sized, flagged unpriced
            {
                "job_name": "valid_f_series",
                "start_time": 46000 + 2 / 24,
                "end_time": 46000 + 3 / 24,
                "dbus": 5,
                "cost_usd": 1,
                "driver_node_type": "Standard_F8s_v2",
                "max_workers": 2,
                "avg_workers": 1,
            },
            # Newer v6/v7 & GPU SKUs from Microsoft Learn -> sized, flagged unpriced
            {
                "job_name": "valid_v7_and_gpu",
                "start_time": 46000 + 4 / 24,
                "end_time": 46000 + 5 / 24,
                "dbus": 8,
                "cost_usd": 2,
                "driver_node_type": "Standard_D16ds_v7",
                "max_workers": 0,
                "avg_workers": 0,
            },
        ],
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    estimate = adapter.estimate_source_capacity(adapter.parse(workbook, match))
    metrics = estimate.summary_metrics

    assert estimate.modeled_count == 4
    assert estimate.excluded_count == 0
    assert metrics["pricing_included"] == "partial"
    assert metrics["pricing_unmapped_runs"] == 2
    assert metrics["pricing_unmapped_skus"] == "Standard_D16ds_v7, Standard_F8s_v2"


def test_databricks_capacity_detects_duplicate_vm_sku_across_arm_and_short_notations(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "dup-notation.xlsx",
        [
            {
                "job_name": "dup_notation_job",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 5,
                "cost_usd": 1,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 2,
                "avg_workers": 1,
            }
        ],
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    capacity = package.metadata["databricks_capacity"]
    assert isinstance(capacity, dict)
    pricing = capacity["ubs_pricing"]
    assert isinstance(pricing, dict)
    vm_rates = pricing["vm_rates"]
    assert isinstance(vm_rates, dict)
    mutated = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {
                    **capacity,
                    "ubs_pricing": {
                        **pricing,
                        "vm_rates": {
                            **vm_rates,
                            "E8ads v6": {
                                "vcores": 8,
                                "payg_hour": 0.9,
                                "one_year_hour": 0.6,
                                "three_year_hour": 0.4,
                            },
                        },
                    },
                },
            }
        }
    )
    estimate = adapter.estimate_source_capacity(mutated)
    assert estimate.status == "blocked"
    assert estimate.modeled_count == 0
    assert estimate.excluded_count == 1
    assert "Duplicate driver VM SKU" in estimate.excluded_rows[0].reason


def test_databricks_capacity_honors_microsoft_list_pricing_and_emits_peak_costs(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    """Microsoft list pricing uses E6/E7 list rates over O5/O6 and emits Peak costs."""
    workbook = databricks_workbook_factory(
        tmp_path / "ms-list.xlsx",
        [
            {
                "job_name": f"concurrent_{i}",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 4,
                "avg_workers": 4,
            }
            for i in range(4)
        ],
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    cap = dict(package.metadata["databricks_capacity"])  # type: ignore[arg-type]
    pricing = dict(cap["ubs_pricing"])  # type: ignore[arg-type]
    pricing["pricing_basis"] = "Microsoft list"
    pricing["fabric_payg_selected_cu_hour"] = 0.22
    pricing["fabric_1y_selected_cu_term"] = 1146.0
    # O5/O6 still carry UBS net constants — must be ignored under Microsoft list!
    pricing["fabric_payg_selected_cu_month"] = 95.5
    pricing["fabric_1y_selected_cu_month"] = 49.66
    mutated = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {**cap, "ubs_pricing": pricing},
            }
        }
    )
    res = adapter.estimate_source_capacity(mutated)
    sm = res.summary_metrics
    assert sm["pricing_basis"] == "Microsoft list"
    # Optimized=F8 (20 CUs = 40 vCores), Peak=F32 (80 CUs = 160 vCores -> F32 burst 192)
    assert sm["optimized_sku"] == "F8"
    assert sm["peak_sku"] == "F32"
    assert sm["fabric_payg_cost_monthly"] == pytest.approx(8 * 0.22 * 730)
    assert sm["fabric_1y_cost_monthly"] == pytest.approx(8 * (1146.0 / 12))
    assert sm["fabric_peak_payg_cost_monthly"] == pytest.approx(32 * 0.22 * 730)
    assert sm["fabric_peak_1y_cost_monthly"] == pytest.approx(32 * (1146.0 / 12))


def test_databricks_capacity_honors_assumptions_controls_and_exceeds_f8192(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    """Assumptions controls (Base/Maximum/idle/Non-Spark) and >F8192 ceiling are honored."""
    workbook = databricks_workbook_factory(
        tmp_path / "assumptions-and-overflow.xlsx",
        [
            {
                "job_name": "j1",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 10,
                "avg_workers": 2,
            }
        ],
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    cap = dict(package.metadata["databricks_capacity"])  # type: ignore[arg-type]

    # 1. Base sizing + Maximum workers + 0 idle + Non-Spark compute
    mut_base = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {
                    **cap,
                    "assumptions": {
                        "sizing_basis": "Base",
                        "worker_scenario": "Maximum",
                        "fabric_idle_minutes_per_run": 0.0,
                        "non_spark_cu_hours_per_day": 240.0,
                        "non_spark_concurrent_cus": 10.0,
                    },
                },
            }
        }
    )
    res_base = adapter.estimate_source_capacity(mut_base)
    sm_base = res_base.summary_metrics
    assert sm_base["sizing_basis"] == "base"
    assert sm_base["worker_scenario"] == "maximum"
    # Max workers=10 -> 44 CUs; 1h + 0 idle = 44 CUh; Base + 10 NS = 54 CUs -> F64
    assert sm_base["observed_spark_cu_hours"] == pytest.approx(44.0)
    assert sm_base["peak_sku"] == "F64"
    assert sm_base["observed_scheduled_hours"] == pytest.approx(24.0)

    # Required units are base CUs: 44 raw Spark CUs + 10 non-Spark CUs (ADR-003).
    assert sm_base["peak_spark_cus"] == pytest.approx(44.0)
    assert sm_base["peak_required_cus"] == pytest.approx(54.0)

    # 2. Workload exceeding F8192 reports the catalog's unified overflow label (ADR-003)
    # while preserving Databricks costs
    mut_big = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {
                    **cap,
                    "assumptions": {"non_spark_cu_hours_per_day": 240000.0},
                },
            }
        }
    )
    res_big = adapter.estimate_source_capacity(mut_big)
    sm_big = res_big.summary_metrics
    assert sm_big["recommended_sku"] == "Multiple capacities (>F8192)"
    assert sm_big["peak_sku"] == "Multiple capacities (>F8192)"
    assert sm_big["exceeds_max_sku"] == "true"
    assert "fabric_payg_cost_observed" not in sm_big
    assert sm_big["source_total_payg_cost_observed"] == pytest.approx(3.0)


def test_databricks_capacity_composite_run_settings_and_blank_include_default(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    """RunSettings matches composite keys and defaults blank Include to Y."""
    workbook = databricks_workbook_factory(
        tmp_path / "composite-rs.xlsx",
        [
            {
                "job_name": "repeated_job",
                "start_time": "2026-09-15 01:00:00",
                "end_time": "2026-09-15 02:00:00",
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 2,
                "avg_workers": 2,
            },
            {
                "job_name": "repeated_job",
                "start_time": "2026-09-15 05:00:00",
                "end_time": "2026-09-15 06:00:00",
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 2,
                "avg_workers": 2,
            },
        ],
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    cap = dict(package.metadata["databricks_capacity"])  # type: ignore[arg-type]
    mutated = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {
                    **cap,
                    "run_settings": [
                        {
                            "job_name": "repeated_job",
                            "start_time": "2026-09-15 01:00:00",
                            "end_time": "2026-09-15 02:00:00",
                            "include": "N",
                            "worker_sku_override": "",
                        },
                        {
                            "job_name": "repeated_job",
                            "start_time": "2026-09-15 05:00:00",
                            "end_time": "2026-09-15 06:00:00",
                            "include": "",  # blank Include must default to Y!
                            "worker_sku_override": "Standard_E8ads_v6",
                        },
                    ],
                },
            }
        }
    )
    res = adapter.estimate_source_capacity(mutated)
    sm = res.summary_metrics
    assert sm["included_runs"] == 1
    assert sm["manually_excluded_runs"] == 1
    assert sm["invalid_runs"] == 0
    # Driver D4ads_v5 (4 vCPU) + 2 * E8ads_v6 (16 vCPU) = 20 vCPU = 10 CUs
    assert sm["peak_average_allocation_cus"] == pytest.approx(10.0)


def test_databricks_capacity_parses_formatted_numbers_and_flexible_timestamps(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    """Text currency/comma numbers, single-digit ISO hours, and US/IN slash dates parse cleanly."""
    workbook = databricks_workbook_factory(
        tmp_path / "flex-formats.xlsx",
        [
            {
                "job_name": "single_hr",
                "start_time": "2026-09-15 9:03:00",
                "end_time": "2026-09-15 9:33:00",
                "dbus": "1,234.50",
                "cost_usd": "$370.35",
                "driver_node_type": "D4ads v5",
                "max_workers": "4",
                "avg_workers": "2.5",
            },
            {
                "job_name": "us_slash",
                "start_time": "9/15/2026 12:00:00",
                "end_time": "9/15/2026 12:30:00",
                "dbus": "10",
                "cost_usd": "-",
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 2,
                "avg_workers": 1,
            },
            {
                "job_name": "in_slash",
                "start_time": "15/9/2026 14:00:00",
                "end_time": "15/9/2026 14:30:00",
                "dbus": "5.5",
                "cost_usd": "1.65",
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 2,
                "avg_workers": 1,
            },
        ],
        include_ubs_pricing=True,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    res = adapter.estimate_source_capacity(package)
    sm = res.summary_metrics
    assert sm["included_runs"] == 3
    assert sm["invalid_runs"] == 0
    assert sm["reported_dbus"] == pytest.approx(1250.0)


def test_databricks_adapter_reads_pricing_and_assumptions_string_and_numeric_controls(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    """Adapter reads both string and numeric controls from Pricing & Assumptions."""
    workbook = databricks_workbook_factory(
        tmp_path / "pa-sheet.xlsx",
        [
            {
                "job_name": "pa_job",
                "start_time": "2026-09-15 00:00:00",
                "end_time": "2026-09-15 01:00:00",
                "dbus": 10.0,
                "cost_usd": 3.0,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 10,
                "avg_workers": 1,
            },
        ],
        include_ubs_pricing=True,
        pricing_assumptions_rows=[
            ("Pricing basis", "Microsoft list"),
            ("Commercial reference hours / month", 730),
            ("Spark vCores per CU", 2),
            ("Fabric / source runtime ratio", 1),
            ("Fabric idle minutes / run", 0),
            ("Sizing headroom", 1),
            ("Sizing basis", "Base"),
            ("Fabric worker scenario", "Maximum"),
            ("Non-Spark compute CU-hours/day", 24),
            ("Non-Spark concurrent CUs", 0),
            ("Activation buffer minutes", 15),
            ("Long-run warning threshold hours", 24),
        ],
    )

    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    cap = package.metadata["databricks_capacity"]
    assert isinstance(cap, dict)
    assumptions = cap["assumptions"]
    assert isinstance(assumptions, dict)
    assert assumptions["sizing_basis"] == "Base"
    assert assumptions["worker_scenario"] == "Maximum"
    assert assumptions["pricing_basis"] == "Microsoft list"
    assert assumptions["fabric_idle_minutes_per_run"] == 0
    assert assumptions["non_spark_cu_hours_per_day"] == 24

    res = adapter.estimate_source_capacity(package)
    sm = res.summary_metrics
    assert sm["sizing_basis"] == "base"
    assert sm["worker_scenario"] == "maximum"
    # Driver 8 + 10 max workers * 8 = 88 vCores = 44 CUs; 1h + 0 idle = 44 CUh
    assert sm["observed_spark_cu_hours"] == pytest.approx(44.0)
    assert sm["worst_rolling_24h_cu_hours"] == pytest.approx(44.0)


def test_databricks_capacity_uses_builtin_ubs_pricing_without_pricing_sheet(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "telemetry-only.xlsx",
        [
            {
                "job_name": "orders",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 4,
                "avg_workers": 2,
            }
        ],
        include_ubs_pricing=False,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)

    # 1. Default without org discount plugin: public Azure Retail list pricing (0% discount)
    list_estimate = adapter.estimate_source_capacity(package)
    list_metrics = list_estimate.summary_metrics
    assert list_metrics["pricing_included"] == "true"
    assert list_metrics["pricing_source"] == "Azure Retail List Pricing"
    assert list_metrics["pricing_region"] == "westeurope"
    assert list_metrics["pricing_basis"] == "Azure Retail list"
    assert list_metrics["dbu_list_unit_rate"] == pytest.approx(0.3)
    assert list_metrics["dbu_discount"] == pytest.approx(0.0)
    assert list_metrics["dbu_selected_unit_rate"] == pytest.approx(0.3)
    assert list_metrics["vm_payg_discount"] == pytest.approx(0.0)
    assert list_metrics["vm_ri_discount"] == pytest.approx(0.0)
    assert float(list_metrics["source_dbu_cost_observed"]) == pytest.approx(10 * 0.3)

    # 2. With optional org pricing plugin profile: applies org net discounts
    from etl_pricing_org import ORG_PRICING_PROFILE

    estimate = adapter.estimate_source_capacity(
        package, pricing_profile=ORG_PRICING_PROFILE
    )
    metrics = estimate.summary_metrics
    assert metrics["pricing_included"] == "true"
    assert metrics["pricing_source"] == "Organization Commercial Pricing"
    assert metrics["pricing_region"] == "westeurope"
    assert metrics["pricing_basis"] == "Org net"
    assert metrics["dbu_list_unit_rate"] == pytest.approx(0.3)
    assert metrics["dbu_discount"] == pytest.approx(0.496)
    assert metrics["dbu_selected_unit_rate"] == pytest.approx(0.1512)
    assert metrics["vm_payg_discount"] == pytest.approx(0.38)
    assert metrics["vm_ri_discount"] == pytest.approx(0.15)
    assert float(metrics["source_dbu_cost_observed"]) == pytest.approx(10 * 0.3 * (1 - 0.496))
    assert float(metrics["fabric_1y_cost_monthly"]) > 0
    assert float(metrics["fabric_payg_cost_monthly"]) > 0
    assert float(metrics["source_vm_payg_cost_observed"]) > 0
    assert float(metrics["source_vm_1y_cost_observed"]) > 0
    assert float(metrics["source_vm_3y_cost_observed"]) > 0
    assert float(metrics["source_total_1y_cost_observed"]) > 0
    assert float(metrics["source_total_payg_cost_observed"]) > 0
    assert float(metrics["source_total_3y_cost_observed"]) > 0


def test_databricks_capacity_applies_assumptions_dbu_and_vm_discounts_from_list_rates(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "custom-discounts.xlsx",
        [
            {
                "job_name": "orders",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 100,
                "cost_usd": 30,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 2,
                "avg_workers": 1,
            }
        ],
        include_ubs_pricing=False,
        pricing_assumptions_rows=[
            ("Pricing basis", "UBS net"),
            ("Metered PAYG discount", 0.25),
            ("VM reservation discount", 0.10),
            ("DBU discount", 0.40),
            ("Scenario DBU list unit price", 0.50),
        ],
    )

    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)
    estimate = adapter.estimate_source_capacity(package)
    metrics = estimate.summary_metrics

    assert metrics["pricing_included"] == "true"
    assert metrics["dbu_discount"] == pytest.approx(0.40)
    assert metrics["vm_payg_discount"] == pytest.approx(0.25)
    assert metrics["vm_ri_discount"] == pytest.approx(0.10)
    assert metrics["dbu_selected_unit_rate"] == pytest.approx(0.30)
    assert metrics["source_dbu_cost_observed"] == pytest.approx(30.0)
    # Standard_D4ads_v5 list PAYG is $0.25/h -> 25% off = $0.1875/h x 2 VM-hours = $0.375
    assert metrics["source_vm_payg_cost_observed"] == pytest.approx(2 * 0.25 * 0.75)

    # Switching to Microsoft list zeroes discounts and uses list rates
    cap = dict(package.metadata["databricks_capacity"])  # type: ignore[arg-type]
    assumptions = dict(cap["assumptions"])  # type: ignore[arg-type]
    assumptions["pricing_basis"] = "Microsoft list"
    list_pkg = package.model_copy(
        update={
            "metadata": {
                **package.metadata,
                "databricks_capacity": {**cap, "assumptions": assumptions},
            }
        }
    )
    list_metrics = adapter.estimate_source_capacity(list_pkg).summary_metrics
    assert list_metrics["dbu_discount"] == pytest.approx(0.0)
    assert list_metrics["vm_payg_discount"] == pytest.approx(0.0)
    assert list_metrics["vm_ri_discount"] == pytest.approx(0.0)
    assert list_metrics["source_dbu_cost_observed"] == pytest.approx(50.0)
    assert list_metrics["source_vm_payg_cost_observed"] == pytest.approx(2 * 0.25)


def test_databricks_builtin_pricing_reports_freshness_and_missing_reservations(
    tmp_path: Path,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "no-ri.xlsx",
        [
            {
                "job_name": "orders",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_F8s_v2",
                "max_workers": 2,
                "avg_workers": 1,
            }
        ],
        include_ubs_pricing=False,
    )
    adapter = DatabricksWorkbookAdapter()
    match = adapter.probe(workbook, workbook.name)
    assert match is not None
    package = adapter.parse(workbook, match)

    fresh = estimate_databricks_capacity(package, now=datetime(2027, 1, 6, tzinfo=UTC))
    stale = estimate_databricks_capacity(package, now=datetime(2027, 1, 7, tzinfo=UTC))

    assert fresh.summary_metrics["pricing_captured_at"] == "2026-12-07"
    assert fresh.summary_metrics["pricing_data_age_days"] == 30
    assert "pricing_freshness_warning" not in fresh.summary_metrics
    assert stale.summary_metrics["pricing_data_age_days"] == 31
    assert "31 days old" in str(stale.summary_metrics["pricing_freshness_warning"])
    # Standard_F8s_v2 has no reservation: the RI cost keeps using PAYG and is flagged.
    assert fresh.summary_metrics["pricing_ri_unavailable_skus"] == "Standard_F8s_v2"
    assert fresh.summary_metrics["source_vm_1y_cost_observed"] == pytest.approx(
        fresh.summary_metrics["source_vm_payg_cost_observed"]
    )
    assert fresh.recommendations == stale.recommendations