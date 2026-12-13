"""Per-run Fabric capacity estimates and source-plugin capacity telemetry."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from accelerator.intake.uploads import BoundedUploadRoute
from accelerator.runtime.capacity import source_capacity_invalid_rows_csv
from accelerator.server.dependencies import require_feature, run_service
from etl_migration_core.contracts.spi import TargetCapacityResult
from etl_target_fabric.capacity.model import CapacityPortfolioEstimate, CapacityUpdate, capacity_csv

router = APIRouter(route_class=BoundedUploadRoute)


@router.get(
    "/api/runs/{identity}/capacity",
    response_model=CapacityPortfolioEstimate,
)
def get_capacity(
    identity: str,
    business_domain: str = "",
) -> CapacityPortfolioEstimate:
    require_feature("capacity_planning")
    try:
        return run_service().get_capacity(identity, business_domain)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get(
    "/api/runs/{identity}/source-capacity",
    response_model=list[TargetCapacityResult],
)
def get_source_capacity(
    identity: str,
    business_domain: str = "",
) -> list[TargetCapacityResult]:
    """Return optional capacity estimates contributed by source plugins."""
    require_feature("capacity_planning")
    try:
        return run_service().get_source_capacity(identity, business_domain)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.get("/api/runs/{identity}/source-capacity/invalid-rows.csv")
def export_source_capacity_invalid_rows(
    identity: str,
    business_domain: str = "",
) -> Response:
    """Export auto-excluded invalid source capacity rows as a formula-safe CSV."""
    require_feature("capacity_planning")
    try:
        estimates = run_service().get_source_capacity(identity, business_domain)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return Response(
        source_capacity_invalid_rows_csv(estimates),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="databricks-invalid-rows.csv"'
        },
    )


@router.put(
    "/api/runs/{identity}/capacity",
    response_model=CapacityPortfolioEstimate,
)
def update_capacity(
    identity: str,
    update: CapacityUpdate,
    business_domain: str = "",
) -> CapacityPortfolioEstimate:
    require_feature("capacity_planning")
    try:
        return run_service().update_capacity(identity, update, business_domain)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/api/runs/{identity}/capacity/export")
def export_capacity(
    identity: str,
    format: Literal["json", "csv"] = "json",
    business_domain: str = "",
) -> Response:
    require_feature("capacity_planning")
    try:
        estimate = run_service().get_capacity(identity, business_domain)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if format == "csv":
        return Response(
            capacity_csv(estimate),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="capacity-estimate.csv"'},
        )
    return Response(
        estimate.model_dump_json(indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="capacity-estimate.json"'},
    )
