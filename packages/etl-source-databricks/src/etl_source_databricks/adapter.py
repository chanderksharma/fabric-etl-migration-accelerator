"""Secure parser for the repository-owned Databricks job inventory workbook."""

from __future__ import annotations

import hashlib
import math
import posixpath
import re
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element, ParseError
from xml.parsers import expat

from defusedxml import ElementTree, expatreader
from defusedxml.common import DefusedXmlException
from pydantic import JsonValue

from etl_migration_core.contracts.ir import (
    EXTENSIBLE_SOURCE_IR_VERSION,
    AssetType,
    EtlAsset,
    EtlGraph,
    EtlNode,
    EtlPackage,
    GraphKind,
    NodeKind,
    SourceLocation,
)
from etl_migration_core.contracts.spi import (
    PricingDiscountProfile,
    SourceDesignStage,
    SourceFabricDesign,
    TargetCapacityResult,
)
from etl_migration_core.intake.archive import (
    InputRejectedError,
    validate_archive_entries,
)
from etl_migration_core.intake.domain import DiscoveryLimits
from etl_migration_core.sources.base import SourceMatch
from etl_source_databricks.vm_catalog import normalize_vm_sku_key

# Preserve selection priority for legacy workbooks with multiple inventory sheets.
DATABRICKS_INVENTORY_SHEETS = ("Job Inputs", "Job Inputs2")
DATABRICKS_INVENTORY_COLUMNS = (
    "job_name",
    "dbus",
    "cost_usd",
    "start_time",
    "end_time",
    "max_driver_cpu_usage",
    "avg_driver_cpu_usage",
    "max_driver_mem_usage",
    "max_driver_mem_swap",
    "driver_net_write",
    "driver_net_read",
    "driver_node_type",
    "max_workers",
    "avg_workers",
    "max_cpu_usage",
    "avg_cpu_usage",
    "max_worker_mem_usage",
    "max_worker_mem_swap",
    "worker_net_write",
    "worker_net_read",
)

MAX_WORKBOOK_BYTES = 500 * 1024 * 1024
MAX_XML_MEMBER_BYTES = 25 * 1024 * 1024
MAX_INVENTORY_ROWS = 1_000_000
MAX_STREAMED_XML_BYTES = DiscoveryLimits().max_archive_uncompressed_bytes
_STREAM_CHUNK_BYTES = 1024 * 1024
CAPACITY_RUN_COLUMNS = (
    "job_name", "dbus", "cost_usd", "start_time", "end_time",
    "driver_node_type", "max_workers", "avg_workers", "business_domain",
    "source_row",
)
_INVENTORY_COLUMN_COUNT = len(DATABRICKS_INVENTORY_COLUMNS)
_METRIC_COLUMN_INDEXES: tuple[tuple[int, str], ...] = tuple(
    (index, column)
    for index, column in enumerate(DATABRICKS_INVENTORY_COLUMNS)
    if column not in {"job_name", "driver_node_type"}
)
_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_EXPAT_SHEET_DATA_TAG = f"{_MAIN_NS} sheetData"
_EXPAT_ROW_TAG = f"{_MAIN_NS} row"
_EXPAT_CELL_TAG = f"{_MAIN_NS} c"
_EXPAT_VALUE_TAG = f"{_MAIN_NS} v"
_EXPAT_INLINE_TAG = f"{_MAIN_NS} is"
_EXPAT_TEXT_TAG = f"{_MAIN_NS} t"
_EXPAT_SI_TAG = f"{_MAIN_NS} si"
_CELL_REF_RE = re.compile(r"^([A-Z]+)[1-9][0-9]*$")


class _StopStreaming(Exception):
    """Internal control-flow sentinel to stop XML streaming once the header is read."""


class DatabricksWorkbookAdapter:
    """Parse Databricks job-run telemetry from the approved Excel contract."""

    adapter_id = "databricks-workbook"
    supported_extensions = (".xlsx",)
    platform = "databricks"
    product = "Databricks"
    adapter_version = "1.0.0"
    parser_version = "1.1.0"
    registry_version = "2026.11.1"
    rules_version = "1.0.0"

    def probe(self, path: Path, display_path: str) -> SourceMatch | None:
        """Recognize inventory worksheets by their required columns, not their names."""
        if path.suffix.casefold() != ".xlsx" or not path.is_file():
            return None
        try:
            with _validated_workbook(path) as workbook:
                _inventory_sheet(workbook, _shared_strings(workbook))
        except (
            InputRejectedError,
            KeyError,
            OSError,
            ParseError,
            ValueError,
            zipfile.BadZipFile,
        ):
            return None
        return SourceMatch(
            adapter_id=self.adapter_id,
            platform=self.platform,
            product=self.product,
            asset_type="job_inventory",
            confidence=100,
            display_path=display_path,
        )

    def parse(self, path: Path, match: SourceMatch) -> EtlPackage:
        """Parse one workbook into one canonical asset per Databricks job."""
        source_sha256 = _sha256_bounded(path, MAX_WORKBOOK_BYTES)
        grouped: dict[str, _JobInventory] = {}
        runs: list[JsonValue] = []
        text_values: dict[str, str] = {}
        with _validated_workbook(path) as workbook:
            shared_strings = _shared_strings(workbook)
            sheet_name, sheet_path = _inventory_sheet(workbook, shared_strings)
            _parse_inventory_rows(
                workbook,
                sheet_path,
                sheet_name,
                shared_strings,
                grouped,
                runs,
                text_values,
            )
            ubs_pricing = (
                {}
                if sheet_name == "UBS Pricing"
                else _read_ubs_pricing_from_workbook(workbook, shared_strings)
            )
            run_settings = (
                []
                if sheet_name == "Capacity Model"
                else _read_run_settings_from_workbook(workbook, shared_strings)
            )
            assumptions = (
                {}
                if sheet_name == "Pricing & Assumptions"
                else _read_assumptions_from_workbook(workbook, shared_strings)
            )
        if not grouped:
            raise ValueError(f"{sheet_name} must contain at least one job row")
        raw_vm_rates = ubs_pricing.get("vm_rates")
        vm_vcores: dict[str, JsonValue] = {}
        if isinstance(raw_vm_rates, dict):
            for sku, rate in raw_vm_rates.items():
                if not isinstance(sku, str) or not isinstance(rate, dict):
                    continue
                vcores = rate.get("vcores")
                if (
                    isinstance(vcores, int | float)
                    and not isinstance(vcores, bool)
                    and vcores > 0
                ):
                    vm_vcores[sku] = vcores
        assets = tuple(
            _job_asset(job_name, job_rows, match.display_path, sheet_name)
            for job_name, job_rows in grouped.items()
        )
        capacity_metadata: dict[str, JsonValue] = {
            "run_columns": list(CAPACITY_RUN_COLUMNS),
            "runs": runs,
            "vm_vcores": vm_vcores,
            "ubs_pricing": ubs_pricing,
        }
        if run_settings:
            capacity_metadata["run_settings"] = run_settings
        if assumptions:
            capacity_metadata["assumptions"] = assumptions
        return EtlPackage(
            ir_version=EXTENSIBLE_SOURCE_IR_VERSION,
            source_platform=self.platform,
            source_product=self.product,
            export_id=path.stem,
            source_sha256=source_sha256,
            assets=assets,
            metadata={
                "inventory_contract": {
                    "sheet": sheet_name,
                    "columns": list(DATABRICKS_INVENTORY_COLUMNS),
                    "row_count": len(runs),
                },
                "databricks_capacity": capacity_metadata,
            },
        )

    def estimate_source_capacity(
        self,
        package: EtlPackage,
        *,
        pricing_profile: PricingDiscountProfile | None = None,
    ) -> TargetCapacityResult:
        """Estimate Fabric Spark capacity without generating Fabric artifacts."""
        from etl_source_databricks.capacity import estimate_capacity

        return estimate_capacity(package, pricing_profile=pricing_profile)

    def estimate_source_capacity_for_domain(
        self,
        package: EtlPackage,
        business_domain: str,
        mappings: dict[str, str],
        *,
        pricing_profile: PricingDiscountProfile | None = None,
    ) -> TargetCapacityResult:
        """Estimate Fabric Spark capacity for one optional business domain."""
        from etl_source_databricks.capacity import estimate_capacity

        return estimate_capacity(
            package,
            business_domain,
            mappings,
            pricing_profile=pricing_profile,
        )

    def build_fabric_design(
        self,
        package: EtlPackage,
        asset: EtlAsset,
    ) -> SourceFabricDesign:
        """Return notebook-first planning guidance without generating artifacts."""
        return SourceFabricDesign(
            title="Provisional Fabric Notebook design",
            summary=(
                f"Plan {asset.name} as a Fabric Notebook workload backed by "
                "OneLake, with Fabric Data Pipeline orchestration where scheduling "
                "or multi-step dependencies are required."
            ),
            stages=(
                SourceDesignStage(
                    ordinal=1,
                    label="Source",
                    technology="Databricks job inventory",
                    detail=(
                        "Use the uploaded execution telemetry as sizing evidence; "
                        "obtain notebook and job-task exports before implementation."
                    ),
                ),
                SourceDesignStage(
                    ordinal=2,
                    label="Data",
                    technology="OneLake Lakehouse",
                    detail=(
                        "Land or shortcut Delta data in OneLake and confirm Unity "
                        "Catalog paths, permissions, and table ownership."
                    ),
                ),
                SourceDesignStage(
                    ordinal=3,
                    label="Compute",
                    technology="Fabric Notebook",
                    detail=(
                        "Use PySpark as the default planning target and validate "
                        "libraries, dbutils calls, secrets, mounts, and runtime behavior."
                    ),
                ),
                SourceDesignStage(
                    ordinal=4,
                    label="Orchestration",
                    technology="Fabric Data Pipeline",
                    detail=(
                        "Recreate schedules, parameters, retries, and task dependencies "
                        "after the Databricks job graph is supplied."
                    ),
                ),
                SourceDesignStage(
                    ordinal=5,
                    label="Operations",
                    technology="Fabric monitoring",
                    detail=(
                        "Validate runtime and CU consumption with representative pilots "
                        "and monitor the workload through Fabric Capacity Metrics."
                    ),
                ),
            ),
            assumptions=(
                "Most workload logic is implemented in Databricks notebooks.",
                "The inventory workbook contains telemetry, not executable notebook code.",
                "The design is planning guidance and does not confirm semantic parity.",
            ),
            required_evidence=(
                "Databricks job and task definitions",
                "Notebook or source-file exports",
                "Libraries, cluster policies, and runtime versions",
                "Secret scopes, mounts, and external data bindings",
                "Schedules, retries, dependencies, and service-level objectives",
            ),
            code_generation_supported=False,
        )


@dataclass(slots=True)
class _Metric:
    minimum: float
    maximum: float
    total: float
    count: int

    def add(self, value: float) -> None:
        self.minimum = min(self.minimum, value)
        self.maximum = max(self.maximum, value)
        self.total += value
        self.count += 1


@dataclass(slots=True)
class _JobInventory:
    row_numbers: list[int] = field(default_factory=list)
    node_types: set[str] = field(default_factory=set)
    business_domain: str = ""
    metrics: dict[str, _Metric] = field(default_factory=dict)

    def add_slots(
        self,
        job_name: str,
        row_number: int,
        slots: list[JsonValue],
        raw_domain: JsonValue,
    ) -> None:
        self.row_numbers.append(row_number)
        raw_node_type = slots[11]
        node_type = str(raw_node_type).strip() if raw_node_type is not None else ""
        if node_type:
            self.node_types.add(node_type)
        domain = str(raw_domain or "").strip()
        if domain:
            if self.business_domain and self.business_domain != domain:
                raise ValueError(f"Databricks job {job_name!r} has conflicting business domains")
            self.business_domain = domain
        metrics = self.metrics
        for index, column in _METRIC_COLUMN_INDEXES:
            value = slots[index]
            if (
                isinstance(value, int | float)
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            ):
                number = float(value)
                metric = metrics.get(column)
                if metric is None:
                    metrics[column] = _Metric(number, number, number, 1)
                else:
                    metric.add(number)


def _job_asset(
    job_name: str,
    job_rows: _JobInventory,
    display_path: str,
    sheet_name: str,
) -> EtlAsset:
    run_count = len(job_rows.row_numbers)
    row_numbers_json: list[JsonValue] = list(job_rows.row_numbers)
    node_types_json: list[JsonValue] = [*sorted(job_rows.node_types)]
    metric_summary: dict[str, JsonValue] = {
        column: {
            "minimum": metric.minimum,
            "maximum": metric.maximum,
            "average": metric.total / metric.count,
        }
        for column, metric in job_rows.metrics.items()
    }
    inventory_metadata: dict[str, JsonValue] = {
        "sheet": sheet_name,
        "run_count": run_count,
        "row_numbers": row_numbers_json,
        "driver_node_types": node_types_json,
        "metrics": metric_summary,
    }
    node = EtlNode(
        native_id="job",
        name=job_name,
        operation="databricks_job",
        kind=NodeKind.TASK,
        native_type="Databricks Job",
        properties={
            "run_count": run_count,
            "driver_node_types": node_types_json,
        },
        issues=(
            "Inventory telemetry does not include the Databricks task graph; "
            "review migration semantics manually.",
        ),
        source_location=SourceLocation(
            path=display_path,
            object_path=f"{sheet_name}!{job_name}",
            line=job_rows.row_numbers[0],
        ),
    )
    return EtlAsset(
        native_id=job_name,
        name=job_name,
        asset_type=AssetType.WORKFLOW,
        folder=sheet_name,
        description=f"Databricks job inventory aggregated from {run_count} run(s).",
        orchestration_graph=EtlGraph(
            kind=GraphKind.ORCHESTRATION,
            nodes=(node,),
        ),
        source_location=SourceLocation(
            path=display_path,
            object_path=f"{sheet_name}!{job_name}",
            line=job_rows.row_numbers[0],
        ),
        metadata={
            "business_domain": job_rows.business_domain or "Unassigned",
            "databricks_inventory": inventory_metadata,
        },
    )


def _sha256_bounded(path: Path, max_bytes: int) -> str:
    if path.stat().st_size > max_bytes:
        raise ValueError("Databricks workbook exceeds the parser size limit")
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as stream:
        while chunk := stream.read(_STREAM_CHUNK_BYTES):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("Databricks workbook exceeds the parser size limit")
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _validated_workbook(path: Path) -> Iterator[zipfile.ZipFile]:
    if path.stat().st_size > MAX_WORKBOOK_BYTES:
        raise ValueError("Databricks workbook exceeds the parser size limit")
    with zipfile.ZipFile(path) as workbook:
        validate_archive_entries(path, workbook.infolist(), DiscoveryLimits())
        yield workbook


def _create_defused_expat() -> Any:
    driver: Any = expatreader.create_parser(
        namespaceHandling=1,
        forbid_dtd=True,
        forbid_entities=True,
        forbid_external=True,
    )
    driver.reset()
    return driver._parser


def _resolve_cell_column(reference: str, cache: dict[str, int]) -> int:
    if not reference:
        raise ValueError(f"Invalid workbook cell reference: {reference!r}")
    first = reference[0]
    if not ("A" <= first <= "Z"):
        raise ValueError(f"Invalid workbook cell reference: {reference!r}")
    if len(reference) > 1 and "1" <= reference[1] <= "9":
        letters = first
        digits = reference[1:]
    else:
        pos = 1
        length = len(reference)
        while pos < length and "A" <= reference[pos] <= "Z":
            pos += 1
        letters = reference[:pos]
        digits = reference[pos:]
        if not digits or digits[0] == "0":
            raise ValueError(f"Invalid workbook cell reference: {reference!r}")
    if not digits.isascii() or not digits.isdigit():
        raise ValueError(f"Invalid workbook cell reference: {reference!r}")
    index = cache.get(letters)
    if index is None:
        index = _column_index(letters)
        cache[letters] = index
    return index


def _decode_raw_cell(
    cell_type: str | None,
    raw: str | None,
    shared_strings: list[str],
) -> JsonValue:
    if cell_type == "inlineStr":
        return raw if raw is not None else ""
    if raw is None:
        return None
    if cell_type == "s":
        try:
            return shared_strings[int(raw)]
        except (IndexError, ValueError) as error:
            raise ValueError("Workbook has an invalid shared string reference") from error
    if cell_type in {"str", "e"}:
        return raw
    if cell_type == "b":
        return raw == "1"
    try:
        number = float(raw)
    except ValueError:
        return raw
    if not math.isfinite(number):
        raise ValueError("Workbook contains a non-finite number")
    return int(number) if number.is_integer() else number


def _stream_xml_member(
    workbook: zipfile.ZipFile,
    member_name: str,
    configure: Callable[[Any], None],
) -> None:
    if workbook.getinfo(member_name).file_size > MAX_STREAMED_XML_BYTES:
        raise ValueError(f"Workbook member {member_name} exceeds the parser limit")
    parser = _create_defused_expat()
    configure(parser)
    bytes_read = 0
    try:
        with workbook.open(member_name) as stream:
            while chunk := stream.read(_STREAM_CHUNK_BYTES):
                bytes_read += len(chunk)
                if bytes_read > MAX_STREAMED_XML_BYTES:
                    raise ValueError(
                        f"Workbook member {member_name} exceeds the parser limit"
                    )
                parser.Parse(chunk, False)
            parser.Parse(b"", True)
    except _StopStreaming:
        return
    except (expat.ExpatError, DefusedXmlException) as error:
        raise ValueError("Workbook contains invalid or disallowed XML") from error


def _read_header_row(
    workbook: zipfile.ZipFile,
    sheet_path: str,
    shared_strings: list[str],
) -> dict[int, JsonValue] | None:
    header: dict[int, JsonValue] | None = None
    in_sheet_data = False
    in_row = False
    next_col = 0
    cell_col = -1
    cell_type: str | None = None
    in_inline = False
    capture = False
    chunks: list[str] = []
    col_cache: dict[str, int] = {}

    def start_el(name: str, attrs: dict[str, str]) -> None:
        nonlocal header, in_sheet_data, in_row, next_col
        nonlocal cell_col, cell_type, in_inline, capture
        if name == _EXPAT_SHEET_DATA_TAG:
            in_sheet_data = True
        elif name == _EXPAT_ROW_TAG and in_sheet_data:
            in_row = True
            next_col = 0
            header = {}
        elif name == _EXPAT_CELL_TAG and in_row:
            cell_col = (
                _resolve_cell_column(attrs["r"], col_cache)
                if "r" in attrs
                else next_col
            )
            next_col = cell_col + 1
            cell_type = attrs.get("t")
            in_inline = False
            capture = False
            chunks.clear()
        elif name == _EXPAT_INLINE_TAG and cell_col >= 0 and cell_type == "inlineStr":
            in_inline = True
        elif (
            (name == _EXPAT_VALUE_TAG and cell_col >= 0 and cell_type != "inlineStr")
            or (name == _EXPAT_TEXT_TAG and in_inline)
        ):
            capture = True

    def end_el(name: str) -> None:
        nonlocal in_sheet_data, in_row, cell_col, in_inline, capture
        if name in (_EXPAT_VALUE_TAG, _EXPAT_TEXT_TAG):
            capture = False
        elif name == _EXPAT_INLINE_TAG:
            in_inline = False
        elif name == _EXPAT_CELL_TAG and in_row and cell_col >= 0:
            raw = "".join(chunks) if chunks else None
            if header is not None:
                header[cell_col] = _decode_raw_cell(cell_type, raw, shared_strings)
            cell_col = -1
            chunks.clear()
        elif name == _EXPAT_ROW_TAG and in_row:
            in_row = False
            raise _StopStreaming()
        elif name == _EXPAT_SHEET_DATA_TAG:
            in_sheet_data = False

    def char_data(data: str) -> None:
        if capture:
            chunks.append(data)

    def configure(parser: Any) -> None:
        parser.StartElementHandler = start_el
        parser.EndElementHandler = end_el
        parser.CharacterDataHandler = char_data

    _stream_xml_member(workbook, sheet_path, configure)
    return header


def _parse_inventory_rows(
    workbook: zipfile.ZipFile,
    sheet_path: str,
    sheet_name: str,
    shared_strings: list[str],
    grouped: dict[str, _JobInventory],
    runs: list[JsonValue],
    text_values: dict[str, str],
) -> None:
    in_sheet_data = False
    in_row = False
    is_header = True
    position = 0
    row_number = 0
    count = 0
    header_values: dict[int, JsonValue] = {}
    business_domain_index = -1
    slots: list[JsonValue] = [None] * _INVENTORY_COLUMN_COUNT
    domain_value: JsonValue = None
    has_value = False
    next_col = 0
    cell_col = -1
    cell_type: str | None = None
    in_inline = False
    capture = False
    chunks: list[str] = []
    col_cache: dict[str, int] = {}

    def start_el(name: str, attrs: dict[str, str]) -> None:
        nonlocal in_sheet_data, in_row, position, row_number, next_col
        nonlocal cell_col, cell_type, in_inline, capture, domain_value, has_value
        if name == _EXPAT_CELL_TAG:
            if not in_row:
                return
            col = (
                _resolve_cell_column(attrs["r"], col_cache)
                if "r" in attrs
                else next_col
            )
            next_col = col + 1
            if is_header or col < _INVENTORY_COLUMN_COUNT or col == business_domain_index:
                cell_col = col
                cell_type = attrs.get("t")
                in_inline = False
                capture = False
                chunks.clear()
            else:
                cell_col = -1
        elif name == _EXPAT_VALUE_TAG:
            if cell_col >= 0 and cell_type != "inlineStr":
                capture = True
        elif name == _EXPAT_TEXT_TAG:
            if in_inline:
                capture = True
        elif name == _EXPAT_INLINE_TAG:
            if cell_col >= 0 and cell_type == "inlineStr":
                in_inline = True
        elif name == _EXPAT_ROW_TAG and in_sheet_data:
            position += 1
            raw_r = attrs.get("r")
            row_number = int(raw_r) if raw_r is not None else position
            in_row = True
            next_col = 0
            if not is_header:
                slots[:] = [None] * _INVENTORY_COLUMN_COUNT
                domain_value = None
                has_value = False
        elif name == _EXPAT_SHEET_DATA_TAG:
            in_sheet_data = True

    def end_el(name: str) -> None:
        nonlocal in_sheet_data, in_row, is_header, business_domain_index
        nonlocal cell_col, in_inline, capture, domain_value, has_value, count
        if name in (_EXPAT_VALUE_TAG, _EXPAT_TEXT_TAG):
            capture = False
        elif name == _EXPAT_CELL_TAG:
            if cell_col >= 0:
                if chunks:
                    raw: str | None = chunks[0] if len(chunks) == 1 else "".join(chunks)
                    chunks.clear()
                else:
                    raw = None
                decoded = _decode_raw_cell(cell_type, raw, shared_strings)
                if is_header:
                    header_values[cell_col] = decoded
                elif cell_col < _INVENTORY_COLUMN_COUNT:
                    slots[cell_col] = decoded
                    if decoded not in (None, ""):
                        has_value = True
                elif cell_col == business_domain_index:
                    domain_value = decoded
                    if decoded not in (None, ""):
                        has_value = True
                cell_col = -1
        elif name == _EXPAT_INLINE_TAG:
            in_inline = False
        elif name == _EXPAT_ROW_TAG and in_row:
            in_row = False
            if is_header:
                is_header = False
                for idx, val in header_values.items():
                    if str(val or "").strip().casefold() == "business_domain":
                        business_domain_index = idx
                        break
            elif has_value:
                count += 1
                if count > MAX_INVENTORY_ROWS:
                    raise ValueError(
                        f"Databricks inventory exceeds {MAX_INVENTORY_ROWS} data rows"
                    )
                raw_name = slots[0]
                job_name = str(raw_name).strip() if raw_name is not None else ""
                if len(job_name) > 512:
                    raise ValueError(f"{sheet_name} row {row_number} job_name is too long")
                if job_name:
                    job_name = text_values.setdefault(job_name, job_name)
                    inventory = grouped.get(job_name)
                    if inventory is None:
                        inventory = grouped[job_name] = _JobInventory()
                    inventory.add_slots(job_name, row_number, slots, domain_value)
                v_name = slots[0]
                if isinstance(v_name, str):
                    v_name = text_values.setdefault(v_name, v_name)
                v_node = slots[11]
                if isinstance(v_node, str):
                    v_node = text_values.setdefault(v_node, v_node)
                v_dom = domain_value
                if isinstance(v_dom, str):
                    v_dom = text_values.setdefault(v_dom, v_dom)
                runs.append([
                    v_name,
                    slots[1],
                    slots[2],
                    slots[3],
                    slots[4],
                    v_node,
                    slots[12],
                    slots[13],
                    v_dom,
                    row_number,
                ])
        elif name == _EXPAT_SHEET_DATA_TAG:
            in_sheet_data = False

    def char_data(data: str) -> None:
        if capture:
            chunks.append(data)

    def configure(parser: Any) -> None:
        parser.StartElementHandler = start_el
        parser.EndElementHandler = end_el
        parser.CharacterDataHandler = char_data

    _stream_xml_member(workbook, sheet_path, configure)
    if is_header:
        raise ValueError("Databricks inventory sheet is empty")


def _inventory_sheet(
    workbook: zipfile.ZipFile,
    shared_strings: list[str],
) -> tuple[str, str]:
    sheets, targets = _workbook_sheets(workbook)
    ordered_sheets = sorted(
        sheets,
        key=lambda sheet: sheet.attrib.get("name") not in DATABRICKS_INVENTORY_SHEETS,
    )
    for sheet in ordered_sheets:
        sheet_path = _worksheet_path(workbook, sheet, targets)
        header_values = _read_header_row(workbook, sheet_path, shared_strings)
        if header_values is None:
            continue
        headers = tuple(
            str(header_values.get(index, "") or "").strip()
            for index in range(len(DATABRICKS_INVENTORY_COLUMNS))
        )
        if headers == DATABRICKS_INVENTORY_COLUMNS:
            sheet_name = sheet.attrib.get("name", "")
            if not sheet_name:
                raise ValueError("Databricks inventory sheet has no name")
            return sheet_name, sheet_path
    expected = ", ".join(DATABRICKS_INVENTORY_COLUMNS)
    raise ValueError(
        f"Databricks inventory columns must match this order: {expected}"
    )


def _workbook_sheets(workbook: zipfile.ZipFile) -> tuple[list[Element], dict[str, str]]:
    workbook_xml = _read_xml(workbook, "xl/workbook.xml")
    relationships = _read_xml(workbook, "xl/_rels/workbook.xml.rels")
    targets = {
        relation.attrib["Id"]: relation.attrib["Target"]
        for relation in relationships.findall(
            f"{{{_PACKAGE_REL_NS}}}Relationship"
        )
    }
    sheets = workbook_xml.find(f"{{{_MAIN_NS}}}sheets")
    if sheets is None:
        raise ValueError("Workbook has no sheets")
    return list(sheets), targets


def _sheet_path(
    workbook: zipfile.ZipFile,
    allowed_names: tuple[str, ...],
) -> str:
    sheets, targets = _workbook_sheets(workbook)
    for sheet in sheets:
        if sheet.attrib.get("name") not in allowed_names:
            continue
        return _worksheet_path(workbook, sheet, targets)
    expected = " or ".join(allowed_names)
    raise ValueError(f"Workbook must contain the {expected} sheet")


def _worksheet_path(
    workbook: zipfile.ZipFile,
    sheet: Element,
    targets: dict[str, str],
) -> str:
    relationship_id = sheet.attrib.get(f"{{{_REL_NS}}}id")
    if not relationship_id or relationship_id not in targets:
        raise ValueError(
            "Databricks inventory sheet has no workbook relationship"
        )
    target = targets[relationship_id].lstrip("/")
    resolved = (
        posixpath.normpath(target)
        if target.startswith("xl/")
        else posixpath.normpath(posixpath.join("xl", target))
    )
    if not resolved.startswith("xl/") or resolved not in workbook.namelist():
        raise ValueError(
            "Databricks inventory worksheet path is invalid"
        )
    return resolved


def _read_ubs_pricing_from_workbook(
    workbook: zipfile.ZipFile,
    shared_strings: list[str],
) -> dict[str, JsonValue]:
    try:
        sheet_path = _sheet_path(
            workbook, ("Org Pricing", "Pricing", "UBS Pricing")
        )
    except ValueError:
        return {}
    sheet = _read_xml(workbook, sheet_path)
    sheet_data = sheet.find(f"{{{_MAIN_NS}}}sheetData")
    if sheet_data is None:
        return {}
    rows = list(sheet_data)
    parsed_rows = [_row_values(row, shared_strings) for row in rows]
    header_position = None
    indexes: dict[str, int] = {}
    for position, values in enumerate(parsed_rows):
        names = {
            str(value).strip(): index
            for index, value in values.items()
            if value not in (None, "")
        }
        required = {"VM SKU", "vCPUs"}
        if required.issubset(names):
            header_position = position
            indexes = names
            break
    if header_position is None:
        return {}

    vm_rates: dict[str, JsonValue] = {}
    seen_skus_ci: set[str] = set()
    duplicate_vm_skus: set[str] = set()
    payg_list_index = indexes.get("PAYG list h")
    one_year_list_index = indexes.get("1Y list term")
    three_year_list_index = indexes.get("3Y list term")
    payg_index = indexes.get("Selected PAYG h")
    one_year_index = indexes.get("Selected 1Y h")
    three_year_index = indexes.get("Selected 3Y h")
    for values in parsed_rows[header_position + 1 :]:
        sku = str(values.get(indexes["VM SKU"]) or "").strip()
        if not sku:
            continue
        sku_key = normalize_vm_sku_key(sku)
        if sku_key in seen_skus_ci:
            duplicate_vm_skus.add(sku)
            continue
        seen_skus_ci.add(sku_key)
        vcores = _finite_number(values.get(indexes["vCPUs"]))
        payg = values.get(payg_index) if payg_index is not None else None
        one_year = (
            values.get(one_year_index)
            if one_year_index is not None
            else None
        )
        three_year = (
            values.get(three_year_index)
            if three_year_index is not None
            else None
        )
        entry: dict[str, JsonValue] = {
            "vcores": int(vcores) if vcores is not None and float(vcores).is_integer() else vcores,
            "payg_hour": _finite_number(payg),
            "one_year_hour": _finite_number(one_year),
        }
        if three_year_index is not None:
            entry["three_year_hour"] = _finite_number(three_year)
        if payg_list_index is not None:
            entry["payg_list_hour"] = _finite_number(values.get(payg_list_index))
        if one_year_list_index is not None:
            entry["one_year_list_term"] = _finite_number(values.get(one_year_list_index))
        if three_year_list_index is not None:
            entry["three_year_list_term"] = _finite_number(
                values.get(three_year_list_index)
            )
        vm_rates[sku] = entry

    title = str(parsed_rows[0].get(0) or "") if parsed_rows else ""
    region_match = re.search(r"\|\s*([^|]+?)\s*\|\s*COMPUTE", title, re.IGNORECASE)
    region = (
        region_match.group(1).strip().casefold().replace(" ", "")
        if region_match
        else ""
    )
    payg_row = _find_row(parsed_rows, "Fabric PAYG / CU-hour")
    reservation_row = _find_row(
        parsed_rows, "Fabric 1-year reservation / CU-term"
    )
    pricing_basis = str(payg_row.get(5) or "").strip() if payg_row else ""
    result: dict[str, JsonValue] = {
        "source": "Excel UBS Pricing",
        "region": region,
        "pricing_basis": pricing_basis,
        "fabric_payg_list_cu_hour": _finite_number(payg_row.get(1)),
        "fabric_payg_selected_cu_hour": _finite_number(payg_row.get(4)),
        "fabric_1y_list_cu_term": _finite_number(reservation_row.get(1)),
        "fabric_1y_selected_cu_term": _finite_number(reservation_row.get(4)),
        "fabric_payg_selected_cu_month": _adjacent_value(
            parsed_rows, "Fabric PAYG / CU-month"
        ),
        "fabric_1y_selected_cu_month": _adjacent_value(
            parsed_rows, "Fabric 1Y RI / CU-month"
        ),
        "dbu_selected_unit_rate": _adjacent_value(
            parsed_rows, "Selected DBU unit rate"
        ),
        "dbu_list_unit_rate": _adjacent_value(
            parsed_rows, "Assumed DBU list rate"
        ),
        "dbu_discount": _adjacent_value(
            parsed_rows, "Databricks DBU discount"
        ),
        "vm_payg_discount": _adjacent_value(
            parsed_rows, "VM PAYG discount"
        ),
        "vm_ri_discount": _adjacent_value(
            parsed_rows, "VM RI discount"
        ),
        "pricing_snapshot_serial": _adjacent_value(
            parsed_rows, "Pricing snapshot"
        ),
        "has_three_year_rates": three_year_index is not None,
        "vm_rates": vm_rates,
    }
    if duplicate_vm_skus:
        duplicates_json: list[JsonValue] = [*sorted(duplicate_vm_skus)]
        result["duplicate_vm_skus"] = duplicates_json
    return result


def _read_assumptions_from_workbook(
    workbook: zipfile.ZipFile,
    shared_strings: list[str],
) -> dict[str, JsonValue]:
    """Read editable controls from Pricing & Assumptions if present."""
    try:
        sheet_path = _sheet_path(workbook, ("Pricing & Assumptions",))
    except ValueError:
        return {}
    sheet = _read_xml(workbook, sheet_path)
    sheet_data = sheet.find(f"{{{_MAIN_NS}}}sheetData")
    if sheet_data is None:
        return {}
    parsed_rows = [_row_values(row, shared_strings) for row in sheet_data]
    controls: dict[str, JsonValue] = {}
    label_map: tuple[tuple[str, tuple[str, ...], bool], ...] = (
        (
            "reference_hours_per_month",
            ("Commercial reference hours / month", "Projection hours / month"),
            True,
        ),
        ("spark_vcores_per_cu", ("Spark vCores per CU",), True),
        ("fabric_runtime_ratio", ("Fabric / source runtime ratio",), True),
        ("fabric_idle_minutes_per_run", ("Fabric idle minutes / run",), True),
        ("sizing_headroom", ("Sizing headroom",), True),
        ("sizing_basis", ("Sizing basis",), False),
        ("worker_scenario", ("Fabric worker scenario",), False),
        ("non_spark_cu_hours_per_day", ("Non-Spark compute CU-hours/day",), True),
        ("non_spark_concurrent_cus", ("Non-Spark concurrent CUs",), True),
        ("activation_buffer_minutes", ("Activation buffer minutes",), True),
        ("long_run_threshold_hours", ("Long-run warning threshold hours",), True),
        ("pricing_basis", ("Pricing basis",), False),
        ("vm_payg_discount", ("Metered PAYG discount", "VM PAYG discount"), True),
        ("vm_ri_discount", ("VM reservation discount", "VM RI discount"), True),
        ("dbu_discount", ("DBU discount", "Databricks DBU discount"), True),
        (
            "dbu_list_unit_rate",
            ("Scenario DBU list unit price", "Assumed DBU list rate"),
            True,
        ),
    )
    for key, labels, is_numeric in label_map:
        raw: JsonValue | None = None
        for label in labels:
            raw = _adjacent_raw_value(parsed_rows, label)
            if raw is not None:
                break
        if raw is None:
            continue
        if is_numeric:
            num = _finite_number(raw)
            if num is not None:
                controls[key] = num
        else:
            text = str(raw).strip()
            if text:
                controls[key] = text
    return controls


def _read_run_settings_from_workbook(
    workbook: zipfile.ZipFile,
    shared_strings: list[str],
) -> list[JsonValue]:
    """Stream optional RunSettings (AA:AF) from Capacity Model if present."""
    try:
        sheet_path = _sheet_path(workbook, ("Capacity Model",))
    except ValueError:
        return []
    # Capacity Model RunSettings table occupies columns AA (26) through AF (31).
    key_col = 26
    start_col = 27
    end_col = 28
    include_col = 30
    override_col = 31
    in_sheet_data = False
    in_row = False
    is_header = True
    valid_header = False
    next_col = 0
    cell_col = -1
    cell_type: str | None = None
    in_inline = False
    capture = False
    chunks: list[str] = []
    col_cache: dict[str, int] = {}
    row_cells: dict[int, JsonValue] = {}
    entries: list[JsonValue] = []

    def start_el(name: str, attrs: dict[str, str]) -> None:
        nonlocal in_sheet_data, in_row, next_col, cell_col, cell_type, in_inline, capture
        if name == _EXPAT_CELL_TAG:
            if not in_row:
                return
            col = (
                _resolve_cell_column(attrs["r"], col_cache)
                if "r" in attrs
                else next_col
            )
            next_col = col + 1
            if col in {key_col, start_col, end_col, include_col, override_col}:
                cell_col = col
                cell_type = attrs.get("t")
                in_inline = False
                capture = False
                chunks.clear()
            else:
                cell_col = -1
        elif name == _EXPAT_VALUE_TAG:
            if cell_col >= 0 and cell_type != "inlineStr":
                capture = True
        elif name == _EXPAT_TEXT_TAG:
            if in_inline:
                capture = True
        elif name == _EXPAT_INLINE_TAG:
            if cell_col >= 0 and cell_type == "inlineStr":
                in_inline = True
        elif name == _EXPAT_ROW_TAG and in_sheet_data:
            in_row = True
            next_col = 0
            row_cells.clear()
        elif name == _EXPAT_SHEET_DATA_TAG:
            in_sheet_data = True

    def end_el(name: str) -> None:
        nonlocal in_sheet_data, in_row, is_header, valid_header
        nonlocal cell_col, in_inline, capture
        if name in (_EXPAT_VALUE_TAG, _EXPAT_TEXT_TAG):
            capture = False
        elif name == _EXPAT_INLINE_TAG:
            in_inline = False
        elif name == _EXPAT_CELL_TAG:
            if cell_col >= 0:
                raw = "".join(chunks) if chunks else None
                chunks.clear()
                row_cells[cell_col] = _decode_raw_cell(cell_type, raw, shared_strings)
                cell_col = -1
        elif name == _EXPAT_ROW_TAG and in_row:
            in_row = False
            if is_header:
                is_header = False
                valid_header = (
                    str(row_cells.get(key_col) or "").strip() == "job_name"
                    and str(row_cells.get(include_col) or "").strip() == "Include"
                    and str(row_cells.get(override_col) or "").strip()
                    == "Worker SKU override"
                )
                if not valid_header:
                    raise _StopStreaming()
            elif valid_header:
                raw_key = row_cells.get(key_col)
                key = str(raw_key).strip() if raw_key is not None else ""
                if key:
                    raw_inc = row_cells.get(include_col)
                    inc = str(raw_inc).strip() if raw_inc is not None else ""
                    raw_override = row_cells.get(override_col)
                    override = (
                        str(raw_override).strip()
                        if raw_override is not None
                        else ""
                    )
                    entry: dict[str, JsonValue] = {
                        "job_name": key,
                        "include": inc,
                        "worker_sku_override": override,
                    }
                    raw_start = row_cells.get(start_col)
                    raw_end = row_cells.get(end_col)
                    if raw_start is not None and str(raw_start).strip() != "":
                        entry["start_time"] = raw_start
                    if raw_end is not None and str(raw_end).strip() != "":
                        entry["end_time"] = raw_end
                    entries.append(entry)
        elif name == _EXPAT_SHEET_DATA_TAG:
            in_sheet_data = False

    def char_data(data: str) -> None:
        if capture:
            chunks.append(data)

    def configure(parser: Any) -> None:
        parser.StartElementHandler = start_el
        parser.EndElementHandler = end_el
        parser.CharacterDataHandler = char_data

    try:
        _stream_xml_member(workbook, sheet_path, configure)
    except ValueError:
        return []
    return entries


def _find_row(
    rows: list[dict[int, JsonValue]],
    label: str,
) -> dict[int, JsonValue]:
    return next(
        (
            row
            for row in rows
            if any(str(value or "").strip() == label for value in row.values())
        ),
        {},
    )


def _adjacent_raw_value(
    rows: list[dict[int, JsonValue]],
    label: str,
) -> JsonValue | None:
    for row in rows:
        for index, value in row.items():
            if str(value or "").strip() == label:
                return row.get(index + 1)
    return None


def _adjacent_value(
    rows: list[dict[int, JsonValue]],
    label: str,
) -> float | int | None:
    return _finite_number(_adjacent_raw_value(rows, label))


def _finite_number(value: JsonValue | None) -> float | int | None:
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    ):
        return value
    return None


def _shared_strings(workbook: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in workbook.namelist():
        return []
    strings: list[str] = []
    in_si = False
    in_t = False
    chunks: list[str] = []

    def start_el(name: str, _attrs: dict[str, str]) -> None:
        nonlocal in_si, in_t
        if name == _EXPAT_SI_TAG:
            in_si = True
            chunks.clear()
        elif name == _EXPAT_TEXT_TAG and in_si:
            in_t = True

    def end_el(name: str) -> None:
        nonlocal in_si, in_t
        if name == _EXPAT_TEXT_TAG:
            in_t = False
        elif name == _EXPAT_SI_TAG and in_si:
            in_si = False
            strings.append(
                chunks[0] if len(chunks) == 1 else ("".join(chunks) if chunks else "")
            )
            chunks.clear()

    def char_data(data: str) -> None:
        if in_t:
            chunks.append(data)

    def configure(parser: Any) -> None:
        parser.StartElementHandler = start_el
        parser.EndElementHandler = end_el
        parser.CharacterDataHandler = char_data

    _stream_xml_member(workbook, "xl/sharedStrings.xml", configure)
    return strings


def _read_xml(workbook: zipfile.ZipFile, member_name: str) -> Element:
    try:
        member = workbook.getinfo(member_name)
    except KeyError as error:
        raise ValueError(f"Workbook is missing {member_name}") from error
    if member.file_size > MAX_XML_MEMBER_BYTES:
        raise ValueError(f"Workbook member {member_name} exceeds the parser limit")
    return ElementTree.fromstring(workbook.read(member))


def _row_values(
    row: Element,
    shared_strings: list[str],
) -> dict[int, JsonValue]:
    values: dict[int, JsonValue] = {}
    for cell in row.findall(f"{{{_MAIN_NS}}}c"):
        reference = cell.attrib.get("r", "")
        match = _CELL_REF_RE.fullmatch(reference)
        if match is None:
            raise ValueError(f"Invalid workbook cell reference: {reference!r}")
        values[_column_index(match.group(1))] = _cell_value(cell, shared_strings)
    return values


def _column_index(label: str) -> int:
    index = 0
    for character in label:
        index = index * 26 + ord(character) - ord("A") + 1
    return index - 1


def _cell_value(
    cell: Element,
    shared_strings: list[str],
) -> JsonValue:
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        inline = cell.find(f"{{{_MAIN_NS}}}is")
        if inline is None:
            return ""
        return "".join(
            node.text or "" for node in inline.iter(f"{{{_MAIN_NS}}}t")
        )
    value = cell.find(f"{{{_MAIN_NS}}}v")
    if value is None or value.text is None:
        return None
    raw = value.text
    if cell_type == "s":
        try:
            return shared_strings[int(raw)]
        except (IndexError, ValueError) as error:
            raise ValueError("Workbook has an invalid shared string reference") from error
    if cell_type in {"str", "e"}:
        return raw
    if cell_type == "b":
        return raw == "1"
    try:
        number = float(raw)
    except ValueError:
        return raw
    if not math.isfinite(number):
        raise ValueError("Workbook contains a non-finite number")
    return int(number) if number.is_integer() else number
