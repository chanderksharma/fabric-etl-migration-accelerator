"""FastAPI + Jinja2 + HTMX router for the Python analyst workbench.

Pages live in :mod:`accelerator.ui.routes`, view models in :mod:`accelerator.ui.viewmodels`,
and the injected server callables in :mod:`accelerator.ui.dependencies`.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter

from accelerator.delivery.github import GitHubDeploymentResult, GitHubDeploymentSelection
from accelerator.delivery.gitlab import GitLabDeploymentResult, GitLabDeploymentSelection
from accelerator.runtime.runs import RunService
from accelerator.ui.dependencies import UIDependencies
from accelerator.ui.routes import (
    admin,
    capacity,
    deployment,
    intake,
    plan,
    portfolio,
    runs,
    technical,
)
from accelerator.ui.templating import STATIC_DIR, TEMPLATES_DIR, UI_ROOT, templates
from etl_migration_core.targets.registry import TargetPlatformRegistry

__all__ = ["STATIC_DIR", "TEMPLATES_DIR", "UI_ROOT", "create_ui_router", "templates"]

# Registration order is the historical route order.
_PAGES = (portfolio, admin, intake, runs, plan, technical, capacity, deployment)


def create_ui_router(
    *,
    get_run_service: Callable[[], RunService],
    notify_worker: Callable[[], None],
    get_target_registry: Callable[[], TargetPlatformRegistry],
    dispatch_github: Callable[[str, GitHubDeploymentSelection], GitHubDeploymentResult],
    dispatch_gitlab: Callable[[str, GitLabDeploymentSelection], GitLabDeploymentResult],
) -> APIRouter:
    """Create the server-rendered Jinja2 + HTMX UI router."""
    router = APIRouter(tags=["ui"], include_in_schema=False)
    deps = UIDependencies(
        get_run_service=get_run_service,
        notify_worker=notify_worker,
        get_target_registry=get_target_registry,
        dispatch_github=dispatch_github,
        dispatch_gitlab=dispatch_gitlab,
    )
    for page in _PAGES:
        page.register(router, deps)
    return router