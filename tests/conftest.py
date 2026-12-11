"""Shared pytest configuration."""

from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

AMBIENT_SETTINGS = (
    "ACCELERATOR_STATE_DIR",
    "ACCELERATOR_ARTIFACT_DIR",
    "ACCELERATOR_PLUGIN_ALLOWLIST",
    "ACCELERATOR_LOG_LEVEL",
)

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


@pytest.fixture(autouse=True)
def _isolate_accelerator_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a developer's shell configuration from changing where or how tests run."""
    for name in AMBIENT_SETTINGS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def databricks_workbook_factory() -> Callable[
    ...,
    Path,
]:
    """Create a minimal workbook that follows the Databricks inventory contract."""

    def create(
        path: Path,
        rows: list[dict[str, str | int | float | None]],
        *,
        include_ubs_pricing: bool = False,
        sheet_name: str = "Job Inputs2",
        pricing_assumptions_rows: list[tuple[str, str | int | float]] | None = None,
    ) -> Path:
        columns = (
            (*DATABRICKS_INVENTORY_COLUMNS, "business_domain")
            if any("business_domain" in row for row in rows)
            else DATABRICKS_INVENTORY_COLUMNS
        )
        def column_name(index: int) -> str:
            result = ""
            current = index
            while current:
                current, remainder = divmod(current - 1, 26)
                result = chr(ord("A") + remainder) + result
            return result

        def cell(reference: str, value: str | int | float) -> str:
            if isinstance(value, str):
                return (
                    f'<c r="{reference}" t="inlineStr"><is><t>'
                    f"{escape(value)}</t></is></c>"
                )
            return f'<c r="{reference}"><v>{value}</v></c>'

        xml_rows: list[str] = []
        header_cells = "".join(
            cell(f"{column_name(index)}1", column)
            for index, column in enumerate(columns, start=1)
        )
        xml_rows.append(f'<row r="1">{header_cells}</row>')
        for row_number, row in enumerate(rows, start=2):
            cells = "".join(
                cell(f"{column_name(index)}{row_number}", value)
                for index, column in enumerate(columns, start=1)
                if (value := row.get(column)) is not None
            )
            xml_rows.append(f'<row r="{row_number}">{cells}</row>')

        worksheet = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main"><sheetData>'
            f"{''.join(xml_rows)}</sheetData></worksheet>"
        )
        extra_sheets: list[tuple[str, str]] = []
        if include_ubs_pricing:
            pricing_rows: list[tuple[int, dict[int, str | int | float]]] = [
                (1, {1: "UBS PRICING | WEST EUROPE | COMPUTE ONLY"}),
                (
                    5,
                    {
                        1: "Meter",
                        2: "List USD",
                        3: "Unit",
                        4: "Source",
                        5: "Selected USD rate",
                        6: "Pricing basis",
                        14: "Fabric PAYG / CU-month",
                        15: 95.5,
                    },
                ),
                (
                    6,
                    {
                        1: "Fabric PAYG / CU-hour",
                        2: 0.22,
                        3: "CU-hour",
                        4: "Azure Retail Prices API",
                        5: 0.13,
                        6: "UBS net",
                        14: "Fabric 1Y RI / CU-month",
                        15: 50,
                    },
                ),
                (
                    7,
                    {
                        1: "Fabric 1-year reservation / CU-term",
                        2: 1146,
                        3: "CU-term",
                        4: "Azure Retail Prices API",
                        5: 600,
                        6: "UBS net",
                    },
                ),
                (10, {14: "Selected DBU unit rate", 15: 0.15}),
                (
                    12,
                    {
                        1: "VM SKU",
                        2: "vCPUs",
                        3: "RAM GiB",
                        4: "PAYG list h",
                        5: "1Y list term",
                        6: "3Y list term",
                        7: "Selected PAYG h",
                        8: "Selected 1Y h",
                        9: "Selected 3Y h",
                        14: "Pricing snapshot",
                        15: 46302,
                    },
                ),
                (
                    13,
                    {
                        1: "Standard_E8ads_v6",
                        2: 8,
                        7: 0.5,
                        8: 0.3,
                        9: 0.2,
                    },
                ),
            ]
            pricing_xml = "".join(
                f'<row r="{row_number}">'
                + "".join(
                    cell(f"{column_name(index)}{row_number}", value)
                    for index, value in values.items()
                )
                + "</row>"
                for row_number, values in pricing_rows
            )
            extra_sheets.append(
                (
                    "UBS Pricing",
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<worksheet xmlns="http://schemas.openxmlformats.org/'
                    f'spreadsheetml/2006/main"><sheetData>{pricing_xml}'
                    "</sheetData></worksheet>",
                )
            )
        if pricing_assumptions_rows is not None:
            pa_all_rows: list[tuple[str, str | int | float]] = [
                ("Control", "Value"),
                *pricing_assumptions_rows,
            ]
            pa_xml = "".join(
                f'<row r="{row_number}">'
                f'{cell(f"A{row_number}", key)}'
                f'{cell(f"B{row_number}", value)}'
                "</row>"
                for row_number, (key, value) in enumerate(pa_all_rows, start=1)
            )
            extra_sheets.append(
                (
                    "Pricing & Assumptions",
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<worksheet xmlns="http://schemas.openxmlformats.org/'
                    f'spreadsheetml/2006/main"><sheetData>{pa_xml}'
                    "</sheetData></worksheet>",
                )
            )

        workbook = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/'
            f'2006/relationships"><sheets><sheet name={quoteattr(sheet_name)} '
            'sheetId="1" r:id="rId1"/>'
            + "".join(
                f'<sheet name={quoteattr(name)} sheetId="{idx}" r:id="rId{idx}"/>'
                for idx, (name, _) in enumerate(extra_sheets, start=2)
            )
            + "</sheets></workbook>"
        )
        workbook_relationships = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships"><Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            + "".join(
                f'<Relationship Id="rId{idx}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                f'relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
                for idx in range(2, len(extra_sheets) + 2)
            )
            + "</Relationships>"
        )
        root_relationships = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships"><Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
            'content-types"><Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.sheet.main+xml"/><Override '
            'PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.worksheet+xml"/>'
            + "".join(
                f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.'
                'spreadsheetml.worksheet+xml"/>'
                for idx in range(2, len(extra_sheets) + 2)
            )
            + "</Types>"
        )
        with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", content_types)
            archive.writestr("_rels/.rels", root_relationships)
            archive.writestr("xl/workbook.xml", workbook)
            archive.writestr("xl/_rels/workbook.xml.rels", workbook_relationships)
            archive.writestr("xl/worksheets/sheet1.xml", worksheet)
            for idx, (_, sheet_xml) in enumerate(extra_sheets, start=2):
                archive.writestr(f"xl/worksheets/sheet{idx}.xml", sheet_xml)
        return path

    return create
