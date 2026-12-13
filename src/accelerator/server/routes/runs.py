"""Assessment runs: queue, read, cancel, neutral baselines, exports, and evidence."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from accelerator.intake.uploads import BoundedUploadRoute
from accelerator.runtime.limits import QueueFullError
from accelerator.runtime.models import Run, RunStatus
from accelerator.server.dependencies import (
    limit_http_error,
    logger,
    notify_worker,
    require_feature,
    require_run,
    run_service,
)
from accelerator.server.schemas import Confirmation, RunListResponse
from accelerator.settings import public_error_detail
from accelerator.ui.offline_dashboard import build_offline_dashboard_package
from etl_migration_core.contracts.spi import TargetCapacityResult
from etl_portfolio_assessment.evidence.extractor import EvidenceResponse
from etl_portfolio_assessment.service.schemas import NeutralEstateAssessmentResponse
from etl_target_fabric.capacity.model import CapacityPortfolioEstimate

router = APIRouter(route_class=BoundedUploadRoute)


@router.get("/api/runs", response_model=RunListResponse)
def list_runs(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RunListResponse:
    """List runs ordered newest-first without deserializing full assessment blobs."""
    runs, total = run_service().list_runs(limit=limit, offset=offset)
    return RunListResponse(total=total, limit=limit, offset=offset, runs=runs)


@router.post("/api/runs", response_model=Run, status_code=202)
def confirm_run(confirmation: Confirmation) -> Run:
    try:
        created = run_service().create_run(confirmation.snapshot_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except QueueFullError as error:
        raise limit_http_error(error) from error
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error
    notify_worker()
    return created


@router.get("/api/runs/{identity}", response_model=Run)
def get_run(identity: str, include_result: bool = True) -> Run:
    return require_run(identity, include_result=include_result)


@router.get("/api/runs/{identity}/status", response_model=RunStatus)
def get_run_status(identity: str) -> RunStatus:
    try:
        return run_service().get_run_status(identity)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/api/runs/{identity}/cancel", response_model=Run)
def cancel_run(identity: str) -> Run:
    try:
        return run_service().cancel(identity, include_result=False)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post(
    "/api/runs/{identity}/neutral-assessment",
    response_model=NeutralEstateAssessmentResponse,
)
def assess_run_neutral(identity: str) -> NeutralEstateAssessmentResponse:
    require_run(identity)
    try:
        return run_service().assess_neutral(identity)
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error


@router.get(
    "/api/runs/{identity}/neutral-assessment",
    response_model=NeutralEstateAssessmentResponse,
)
def get_run_neutral_assessment(identity: str) -> NeutralEstateAssessmentResponse:
    require_run(identity)
    try:
        return run_service().get_neutral_assessment(identity)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.get("/api/runs/{identity}/export")
def export_run(identity: str, format: Literal["json", "csv"] = "json") -> Response:
    run = require_run(identity)
    if run.result is None:
        raise HTTPException(status_code=409, detail="Run has no assessment results")
    # The files are fixed contracts, so the routing basis travels beside them as a header.
    basis = {"X-Routing-Basis": run.routing_basis}
    if format == "csv":
        return Response(
            run_service().export_csv(identity),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="assessment.csv"', **basis},
        )
    return Response(
        run.result.model_dump_json(indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="assessment.json"', **basis},
    )


@router.get("/api/runs/{identity}/offline-dashboard")
def download_offline_dashboard(identity: str) -> Response:
    require_feature("offline_dashboard")
    run = require_run(identity)
    if run.result is None or run.status != "completed":
        raise HTTPException(
            status_code=409,
            detail="Complete an assessment before downloading the offline dashboard",
        )
    try:
        service = run_service()
        feature_flags = service.feature_flags()
        domains = sorted(
            {item.business_domain or "Unassigned" for item in run.result.assessments},
            key=str.casefold,
        )
        capacity_by_domain: dict[str, CapacityPortfolioEstimate] = {}
        source_capacity_by_domain: dict[str, list[TargetCapacityResult]] = {}
        capacity = None
        if feature_flags.capacity_planning:
            source_capacity_by_domain[""] = service.get_source_capacity(identity)
            capacity = (
                None
                if source_capacity_by_domain[""]
                else service.get_capacity(identity)
            )
            for domain in domains:
                source_estimates = service.get_source_capacity(identity, domain)
                source_capacity_by_domain[domain] = source_estimates
                if not source_estimates:
                    capacity_by_domain[domain] = service.get_capacity(identity, domain)
        workflow_evidence = {}
        source_diagram_errors = {}
        if (
            feature_flags.technical_details
            and service.supports_technical_details(identity)
        ):
            try:
                evidence_response = service.evidence(identity)
            except (KeyError, OSError, ValueError) as error:
                diagram_reason = f"Source diagram unavailable: {public_error_detail(error, logger)}"
                source_diagram_errors = {
                    item.path: diagram_reason for item in run.result.assessments
                }
            else:
                workflow_evidence = {
                    evidence.workflow_path: evidence for evidence in evidence_response.workflows
                }
                for item in run.result.assessments:
                    if item.path not in workflow_evidence:
                        reason = (
                            "Source diagram omitted because the offline evidence limit was reached."
                            if evidence_response.truncated
                            else "Source diagram evidence was not produced for this workflow."
                        )
                        source_diagram_errors[item.path] = reason
        else:
            source_diagram_errors = {
                item.path: (
                    "Technical Details is disabled by an administrator."
                    if not feature_flags.technical_details
                    else "The source adapter does not provide parsed workflow diagram evidence."
                )
                for item in run.result.assessments
            }
        source_designs = {}
        fabric_design_errors = {}
        for index, item in enumerate(run.result.assessments[:100]):
            try:
                source_design = service.source_fabric_design(identity, index)
            except (KeyError, OSError, ValueError) as error:
                design_reason = public_error_detail(error, logger)
                fabric_design_errors[item.path] = (
                    f"Source-specific Fabric design unavailable: {design_reason}"
                )
            else:
                if source_design is not None:
                    source_designs[item.path] = source_design
        content = build_offline_dashboard_package(
            run,
            capacity,
            assessment_csv=service.export_csv(identity),
            capacity_by_domain=capacity_by_domain,
            source_capacity_by_domain=source_capacity_by_domain,
            workflow_evidence=workflow_evidence,
            source_diagram_errors=source_diagram_errors,
            source_designs=source_designs,
            fabric_design_errors=fabric_design_errors,
            feature_flags=feature_flags,
            technical_details_supported=service.supports_technical_details(identity),
            generation_supported=service.supports_generation(identity),
        )
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error
    return Response(
        content,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="portfolio-assessment-{run.id}.zip"',
            "Cache-Control": "no-store",
            "X-Routing-Basis": run.routing_basis,
        },
    )


@router.get("/api/runs/{identity}/evidence", response_model=EvidenceResponse)
def inspect_evidence(
    identity: str,
    response: Response,
    workflow_index: int | None = None,
) -> EvidenceResponse:
    require_feature("technical_details")
    response.headers["Cache-Control"] = "no-store"
    require_run(identity)
    try:
        return run_service().evidence(identity, workflow_index)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error
