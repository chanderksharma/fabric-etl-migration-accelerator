"""Build a deterministic, self-contained offline portfolio dashboard package."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from accelerator.runtime.capacity import source_capacity_invalid_rows_csv
from accelerator.runtime.features import FeatureFlags
from accelerator.runtime.models import Run
from etl_migration_core.contracts.spi import SourceFabricDesign, TargetCapacityResult
from etl_portfolio_assessment.evidence.extractor import WorkflowEvidence
from etl_target_fabric.capacity.model import CapacityPortfolioEstimate

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_ZIP_TIMESTAMP = (2026, 1, 1, 0, 0, 0)
_README = """Microsoft Fabric ETL Migration Accelerator
Offline Portfolio Assessment Dashboard

Open index.html in a modern browser. The dashboard is self-contained and does
not make network requests. Supporting assessment, workflow, and capacity data
is available under the data directory.
"""


def build_offline_dashboard_package(
    run: Run,
    capacity: CapacityPortfolioEstimate | None,
    *,
    assessment_csv: str,
    capacity_by_domain: dict[str, CapacityPortfolioEstimate] | None = None,
    source_capacity_by_domain: dict[str, list[TargetCapacityResult]] | None = None,
    workflow_evidence: dict[str, WorkflowEvidence] | None = None,
    source_diagram_errors: dict[str, str] | None = None,
    source_designs: dict[str, SourceFabricDesign] | None = None,
    fabric_design_errors: dict[str, str] | None = None,
    feature_flags: FeatureFlags | None = None,
    technical_details_supported: bool | None = None,
    generation_supported: bool | None = None,
) -> bytes:
    """Return a deterministic ZIP containing an offline dashboard and source data."""
    if run.status != "completed" or run.result is None:
        raise ValueError("Complete an assessment before downloading the offline dashboard")

    effective_features = feature_flags or FeatureFlags()
    is_telemetry_only = bool(run.result.assessments) and all(
        str(item.source_platform).casefold() == "databricks"
        for item in run.result.assessments
    )
    has_technical_details = (
        not is_telemetry_only
        if technical_details_supported is None
        else technical_details_supported
    )
    has_code_generation = (
        not is_telemetry_only
        if generation_supported is None
        else generation_supported
    )
    dashboard_data = {
        "runId": run.id,
        "assessmentType": run.assessment_type,
        "status": run.status,
        "routingBasis": run.routing_basis,
        "workflowCount": run.result.workflow_count,
        "failedCount": run.result.failed_count,
        "failures": run.result.failures,
        "features": effective_features.model_dump(mode="json"),
        "capabilities": {
            "technicalDetails": has_technical_details,
            "codeGeneration": has_code_generation,
        },
        "workflows": [
            {
                "path": item.path,
                "sourceProduct": item.source_product,
                "sourcePlatform": item.source_platform,
                "assetType": item.asset_type,
                "nativeId": item.native_id,
                "folder": item.folder,
                "businessDomain": item.business_domain,
                "businessOwner": item.business_owner,
                "toolCount": item.tool_count,
                "connectionCount": item.connection_count,
                "tools": [tool.model_dump(mode="json") for tool in item.tools],
                "complexityScore": item.complexity_score,
                "complexityBand": item.complexity_band,
                "recommendedTarget": item.recommended_target,
                "targetComponents": item.target_components,
                "recommendationReason": item.recommendation_reason,
                "migrationWave": item.migration_wave,
                "estimatedEffortDays": (
                    item.estimated_effort_days
                    if effective_features.estimated_person_days
                    else None
                ),
                "unsupportedTools": item.unsupported_tools,
                "dependencies": item.dependencies,
                "dataSources": item.data_sources,
                "dependencyCount": len(item.dependencies),
                "dataSourceCount": len(item.data_sources),
                "registryVersion": item.registry_version,
                "rulesVersion": item.rules_version,
                "graphSchemaVersion": item.graph_schema_version,
                "sourceDiagram": (
                    workflow_evidence[item.path].model_dump(mode="json")
                    if workflow_evidence and item.path in workflow_evidence
                    else None
                ),
                "sourceDiagramError": (source_diagram_errors or {}).get(item.path),
                "fabricDesign": (
                    source_designs[item.path].model_dump(mode="json")
                    if source_designs and item.path in source_designs
                    else None
                ),
                "fabricDesignError": (fabric_design_errors or {}).get(item.path),
            }
            for item in run.result.assessments
        ],
        "capacity": capacity.model_dump(mode="json") if capacity is not None else None,
        "capacityByDomain": {
            domain: estimate.model_dump(mode="json")
            for domain, estimate in (capacity_by_domain or {}).items()
        },
        "sourceCapacityByDomain": {
            domain: [estimate.model_dump(mode="json") for estimate in estimates]
            for domain, estimates in (source_capacity_by_domain or {}).items()
        },
    }
    environment = Environment(
        loader=FileSystemLoader(_TEMPLATES_DIR),
        autoescape=select_autoescape(("html",)),
        keep_trailing_newline=True,
    )
    index_html = environment.get_template("offline_portfolio_dashboard.html").render(
        data=dashboard_data
    )
    assessment_json = run.result.model_dump_json(indent=2)
    capacity_json = capacity.model_dump_json(indent=2) if capacity is not None else json.dumps(None)
    source_capacity_map = source_capacity_by_domain or {}
    has_source_capacity = any(bool(items) for items in source_capacity_map.values())
    all_domain_source = source_capacity_map.get("") or next(
        (items for items in source_capacity_map.values() if items),
        [],
    )
    excluded_rows_csv = (
        source_capacity_invalid_rows_csv(all_domain_source)
        if any(estimate.excluded_rows for estimate in all_domain_source)
        else None
    )

    output = io.BytesIO()
    with zipfile.ZipFile(
        output,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as archive:
        _write_text(archive, "index.html", index_html)
        _write_text(archive, "README.txt", _README)
        _write_text(archive, "data/assessment.json", assessment_json)
        _write_text(archive, "data/workflows.csv", assessment_csv)
        _write_text(archive, "data/capacity.json", capacity_json)
        if has_source_capacity:
            _write_text(
                archive,
                "data/source-capacity.json",
                json.dumps(dashboard_data["sourceCapacityByDomain"], indent=2),
            )
        if excluded_rows_csv is not None:
            _write_text(
                archive,
                "data/databricks-invalid-rows.csv",
                excluded_rows_csv,
            )
    return output.getvalue()


def _write_text(archive: zipfile.ZipFile, path: str, content: str) -> None:
    info = zipfile.ZipInfo(path, date_time=_ZIP_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o100644 << 16
    archive.writestr(info, content.encode("utf-8"), compresslevel=9)


__all__ = ["build_offline_dashboard_package"]
