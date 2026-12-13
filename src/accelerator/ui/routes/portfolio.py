"""Portfolio overview pages: the workbench shell and the portfolio partial."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from accelerator import __version__
from accelerator.runtime.models import Run
from accelerator.runtime.runs import RunService
from accelerator.settings import Settings
from accelerator.ui.dependencies import UIDependencies
from accelerator.ui.templating import templates
from accelerator.ui.viewmodels import (
    business_domain_options,
    intake_source_context,
    normalize_business_domain,
    portfolio_context,
    recent_runs,
    resolve_active_run,
)


def _base_context(
    request: Request,
    service: RunService,
    *,
    active_tab: str,
    initial_partial: str,
    active_run: Run | None = None,
    business_domain: str = "",
) -> dict[str, object]:
    settings = Settings.from_environment()
    runs = recent_runs(service, active_run=active_run)
    feature_flags = service.feature_flags()
    normalized_domain = normalize_business_domain(active_run, business_domain)
    return {
        "request": request,
        "version": __version__,
        "csrf_token": getattr(request.app.state, "csrf_token", ""),
        "deployment_mode": settings.deployment_mode,
        "allow_local_filesystem": settings.allow_local_filesystem,
        "feature_flags": feature_flags,
        "active_tab": active_tab,
        "initial_partial": initial_partial,
        "runs": runs,
        "active_run_id": active_run.id if active_run else "",
        "run": active_run,
        "business_domains": business_domain_options(active_run),
        "active_business_domain": normalized_domain,
        "snapshot": None,
        "assignment_items": [],
        "error": None,
        "local_path": "",
        "sharepoint_url": "",
        "intake_method": "files",
        **intake_source_context(service, "alteryx"),
    }


def register(router: APIRouter, deps: UIDependencies) -> None:
    """Add the portfolio pages to ``router``."""

    @router.get("/", response_class=HTMLResponse)
    def ui_home(
        request: Request,
        run_id: str | None = None,
        business_domain: str = "",
    ) -> HTMLResponse:
        service = deps.get_run_service()
        feature_flags = service.feature_flags()
        active_run = resolve_active_run(service, run_id) if run_id else None
        if active_run is not None:
            business_domain = normalize_business_domain(active_run, business_domain)
            ctx = _base_context(
                request,
                service,
                active_tab="portfolio",
                initial_partial="partials/portfolio.html",
                active_run=active_run,
                business_domain=business_domain,
            )
            ctx.update(portfolio_context(service, feature_flags, active_run, business_domain))
        else:
            ctx = _base_context(
                request,
                service,
                active_tab="intake",
                initial_partial="partials/intake.html",
                active_run=resolve_active_run(service, None),
                business_domain=business_domain,
            )
        response = templates.TemplateResponse(request, "base.html", ctx)
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get("/ui/portfolio", response_class=HTMLResponse)
    def ui_portfolio(
        request: Request,
        run_id: str | None = None,
        business_domain: str = "",
    ) -> HTMLResponse:
        service = deps.get_run_service()
        feature_flags = service.feature_flags()
        run = resolve_active_run(service, run_id)
        business_domain = normalize_business_domain(run, business_domain)
        return templates.TemplateResponse(
            request,
            "partials/portfolio.html",
            {
                "run": run,
                **portfolio_context(service, feature_flags, run, business_domain),
                "feature_flags": feature_flags,
                "oob_runs": recent_runs(service, active_run=run),
                "business_domains": business_domain_options(run),
                "oob_domains": business_domain_options(run),
                "active_business_domain": business_domain,
            },
        )
