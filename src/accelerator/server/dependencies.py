"""Process-wide server state and the helpers every route module shares.

The application object binds itself here when it is created, so route modules can reach
``app.state`` (the run service, target registry, and worker wake-up) without importing
the application module and creating an import cycle.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException
from starlette.datastructures import State

from accelerator.runtime.features import FeatureKey, feature_name
from accelerator.runtime.limits import (
    InsufficientStorageError,
    QueueFullError,
    ensure_free_space,
)
from accelerator.runtime.models import Run
from accelerator.runtime.runs import RunService
from accelerator.settings import Settings
from accelerator.targets import TargetPlatformRegistry, create_default_target_registry
from etl_migration_core.host import PluginHost
from etl_migration_core.pricing import create_default_pricing_registry

# Server records keep the logger name operators already filter on.
logger = logging.getLogger("accelerator.server.api")
QUEUE_FULL_RETRY_AFTER_SECONDS = 30
_APP: FastAPI | None = None


def bind_app(api: FastAPI) -> None:
    """Register the application whose state the route helpers read."""
    global _APP
    _APP = api


def app_state() -> State:
    if _APP is None:
        raise RuntimeError("The accelerator application has not been created")
    return _APP.state


def new_run_service() -> RunService:
    return RunService.from_settings(Settings.from_environment())


def run_service() -> RunService:
    state = app_state()
    if not hasattr(state, "run_service") or state.run_service.closed:
        state.run_service = new_run_service()
    service: RunService = state.run_service
    return service


def target_registry() -> TargetPlatformRegistry:
    state = app_state()
    if not hasattr(state, "target_registry"):
        state.target_registry = create_default_target_registry(
            plugin_allowlist=Settings.from_environment().plugin_allowlist
        )
    registry: TargetPlatformRegistry = state.target_registry
    return registry


def plugin_host(*, with_sources: bool = True) -> PluginHost:
    """Build the plugin view; target-only endpoints skip opening the run store."""
    return PluginHost(
        run_service().source_registry if with_sources else None,
        target_registry(),
        pricing=(
            run_service().pricing_registry
            if with_sources
            else create_default_pricing_registry()
        ),
        allowlist=Settings.from_environment().plugin_allowlist,
    )


def notify_worker() -> None:
    """Wake the background worker loop immediately when new work is queued."""
    state = app_state()
    wakeup = getattr(state, "worker_wakeup", None)
    loop = getattr(state, "worker_loop", None)
    if isinstance(wakeup, asyncio.Event) and isinstance(loop, asyncio.AbstractEventLoop):
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(wakeup.set)


def require_feature(key: FeatureKey) -> None:
    if not run_service().feature_flags().is_enabled(key):
        raise HTTPException(
            status_code=403,
            detail=f"{feature_name(key)} is disabled by an administrator",
        )


def require_local_filesystem() -> None:
    if not Settings.from_environment().allow_local_filesystem:
        raise HTTPException(
            status_code=403,
            detail="Local filesystem access is disabled in server mode",
        )


def limit_http_error(error: QueueFullError | InsufficientStorageError) -> HTTPException:
    """Map admission-limit refusals to 429 (retry later) and 507 (free disk space)."""
    if isinstance(error, QueueFullError):
        return HTTPException(
            status_code=429,
            detail=str(error),
            headers={"Retry-After": str(QUEUE_FULL_RETRY_AFTER_SECONDS)},
        )
    return HTTPException(status_code=507, detail=str(error))


def require_free_space(path: Path, operation: str) -> None:
    try:
        ensure_free_space(path, Settings.from_environment().min_free_bytes, operation=operation)
    except InsufficientStorageError as error:
        raise limit_http_error(error) from error


def require_run(identity: str, include_result: bool = True) -> Run:
    """Return a run the caller may see, or answer 404."""
    try:
        return run_service().get_run(identity, include_result=include_result)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
