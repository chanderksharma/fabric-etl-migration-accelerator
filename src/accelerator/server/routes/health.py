"""Liveness, readiness, and Prometheus metrics."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

from accelerator import __version__
from accelerator.intake.uploads import BoundedUploadRoute
from accelerator.runtime import metrics
from accelerator.server.dependencies import logger, plugin_host, run_service
from accelerator.server.readiness import failed_readiness_checks
from accelerator.settings import Settings, internal_error_detail

router = APIRouter(route_class=BoundedUploadRoute)


@router.get("/health")
@router.get("/livez")
def health() -> dict[str, str]:
    """Return process liveness status."""
    return {"status": "ok", "version": __version__}


@router.get("/metrics", include_in_schema=False)
def prometheus_metrics() -> PlainTextResponse:
    """Expose in-process counters in Prometheus text format when ACCELERATOR_METRICS=1."""
    if not Settings.from_environment().metrics_enabled:
        raise HTTPException(status_code=404, detail="Not Found")
    depth = run_service().queue_depth()
    gauges: metrics.Gauges = {
        "accelerator_queue_depth": (
            "Runs and generation jobs currently queued or running.",
            {
                (("kind", kind), ("status", status)): float(count)
                for kind, statuses in depth.items()
                for status, count in statuses.items()
            },
        )
    }
    return PlainTextResponse(
        metrics.render_prometheus(gauges),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@router.get("/readyz")
def readiness() -> dict[str, object]:
    """Verify the state database (reachable, current schema), plugins, and registered checks."""
    try:
        service = run_service()
        with service._connection() as connection:
            connection.execute("SELECT 1").fetchone()
        service.check_ready()
        catalog = plugin_host().catalog()
    except Exception as error:
        logger.exception("Readiness check failed")
        raise HTTPException(
            status_code=503, detail=internal_error_detail("Not ready")
        ) from error
    if catalog.failed_count:
        raise HTTPException(
            status_code=503,
            detail=f"{catalog.failed_count} plugin(s) failed to load",
        )
    if failed := failed_readiness_checks():
        raise HTTPException(
            status_code=503,
            detail=internal_error_detail(f"Not ready: {', '.join(failed)} unavailable"),
        )
    return {
        "status": "ready",
        "version": __version__,
        "sources": len(catalog.sources),
        "targets": len(catalog.targets),
        "failed_plugins": catalog.failed_count,
    }
