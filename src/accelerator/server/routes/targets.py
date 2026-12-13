"""Target-platform catalog and per-run target evaluation, previews, and capacity."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from accelerator.intake.uploads import BoundedUploadRoute
from accelerator.runtime.models import RunTargetEvaluation
from accelerator.server.dependencies import (
    plugin_host,
    require_feature,
    require_run,
    run_service,
    target_registry,
)
from accelerator.server.schemas import TargetsResponse
from accelerator.targets import UnknownTargetPlatformError
from etl_migration_core.contracts.spi import (
    TargetCapacityResult,
    TargetGenerationResult,
    TargetPlatformInfo,
    UnsupportedTargetCapabilityError,
)

router = APIRouter(route_class=BoundedUploadRoute)


@router.get("/api/targets", response_model=TargetsResponse)
def list_target_platforms() -> TargetsResponse:
    host = plugin_host(with_sources=False)
    return TargetsResponse(
        targets=list(host.targets()), faults=list(host.target_catalog().faults)
    )


@router.get("/api/targets/{platform_id}", response_model=TargetPlatformInfo)
def get_target_platform(platform_id: str) -> TargetPlatformInfo:
    try:
        return target_registry().get_info(platform_id)
    except UnknownTargetPlatformError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post(
    "/api/runs/{identity}/targets/{platform_id}/evaluate",
    response_model=list[RunTargetEvaluation],
)
def evaluate_run_target(identity: str, platform_id: str) -> list[RunTargetEvaluation]:
    require_feature("fabric_deployment")
    require_run(identity, include_result=False)
    try:
        return run_service().evaluate_target(identity, platform_id, target_registry())
    except UnknownTargetPlatformError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (UnsupportedTargetCapabilityError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post(
    "/api/runs/{identity}/targets/{platform_id}/generate",
    response_model=list[TargetGenerationResult],
)
def generate_run_target(
    identity: str,
    platform_id: str,
    target_kind: str = Query(min_length=1),
) -> list[TargetGenerationResult]:
    require_feature("fabric_deployment")
    require_run(identity, include_result=False)
    try:
        return run_service().generate_for_target(
            identity, platform_id, target_kind, target_registry()
        )
    except UnknownTargetPlatformError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (UnsupportedTargetCapabilityError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get(
    "/api/runs/{identity}/targets/{platform_id}/capacity",
    response_model=list[TargetCapacityResult],
)
def estimate_run_target_capacity(
    identity: str, platform_id: str
) -> list[TargetCapacityResult]:
    require_feature("capacity_planning")
    require_run(identity, include_result=False)
    try:
        return run_service().estimate_target_capacity(
            identity, platform_id, target_registry()
        )
    except UnknownTargetPlatformError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (UnsupportedTargetCapabilityError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get(
    "/api/runs/{identity}/targets/{platform_id}/evaluate",
    response_model=list[RunTargetEvaluation],
)
def get_run_target_evaluation(identity: str, platform_id: str) -> list[RunTargetEvaluation]:
    require_run(identity)
    try:
        return run_service().get_target_evaluations(identity, platform_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
