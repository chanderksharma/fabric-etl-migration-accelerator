"""Assessment run pages: start, progress polling, and cancellation."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from accelerator.runtime.models import WorkflowAssignment
from accelerator.settings import public_error_detail
from accelerator.ui.dependencies import UIDependencies, logger
from accelerator.ui.routes.intake import render_intake
from accelerator.ui.templating import templates
from accelerator.ui.viewmodels import business_domain_options, portfolio_context, recent_runs
from etl_migration_core.intake.archive import InputRejectedError

MAX_ASSIGNMENT_COUNT = 10_000


def register(router: APIRouter, deps: UIDependencies) -> None:
    """Add the run pages to ``router``."""

    @router.post("/ui/runs/start", response_class=HTMLResponse)
    async def ui_start_run(request: Request) -> HTMLResponse:
        service = deps.get_run_service()
        form = await request.form(max_fields=20000)
        snapshot_id = str(form.get("snapshot_id", "")).strip()
        source_family = str(form.get("source_family", "")).strip() or "alteryx"
        try:
            assignment_count = int(str(form.get("assignment_count", "0") or "0").strip())
        except ValueError as error:
            raise HTTPException(
                status_code=400, detail="assignment_count must be an integer"
            ) from error
        if not 0 <= assignment_count <= MAX_ASSIGNMENT_COUNT:
            raise HTTPException(
                status_code=400,
                detail=f"assignment_count must be between 0 and {MAX_ASSIGNMENT_COUNT}",
            )
        domains: dict[str, str] = {}
        owners: dict[str, str] = {}
        for index in range(assignment_count):
            key = str(form.get(f"assignment_key_{index}", "")).strip()
            if not key:
                continue
            domain = str(form.get(f"business_domain_{index}", "")).strip()
            owner = str(form.get(f"business_owner_{index}", "")).strip()
            if domain:
                domains[key] = domain
            if owner:
                owners[key] = owner
        try:
            created = await run_in_threadpool(
                service.create_run, snapshot_id, domains, owners
            )
        except (KeyError, ValueError, InputRejectedError, OSError) as exc:
            snapshot = None
            assignment_items: list[WorkflowAssignment] = []
            try:
                snapshot = service.snapshot_preview(snapshot_id)
                assignment_items = await run_in_threadpool(
                    service.assignment_items, snapshot_id
                )
            except (KeyError, ValueError, OSError):
                pass
            return render_intake(
                request,
                service,
                source_family=source_family,
                snapshot=snapshot,
                assignment_items=assignment_items,
                error=public_error_detail(exc, logger),
            )
        deps.notify_worker()
        return templates.TemplateResponse(
            request,
            "partials/run_progress.html",
            {"run": created},
        )

    @router.get("/ui/runs/{identity}/progress", response_class=HTMLResponse)
    def ui_run_progress(request: Request, identity: str) -> HTMLResponse:
        service = deps.get_run_service()
        status = deps.lookup_run(service.get_run_status, identity)
        if status.status == "completed":
            run = deps.lookup_run(service.get_run, identity)
            feature_flags = service.feature_flags()
            return templates.TemplateResponse(
                request,
                "partials/portfolio.html",
                {
                    "run": run,
                    **portfolio_context(service, feature_flags, run),
                    "feature_flags": feature_flags,
                    "oob_runs": recent_runs(service),
                    "oob_domains": business_domain_options(run),
                    "active_business_domain": "",
                },
            )
        return templates.TemplateResponse(
            request,
            "partials/run_progress.html",
            {"run": status},
        )

    @router.post("/ui/runs/{identity}/cancel", response_class=HTMLResponse)
    def ui_cancel_run(request: Request, identity: str) -> HTMLResponse:
        run = deps.lookup_run(deps.get_run_service().cancel, identity)
        return templates.TemplateResponse(
            request,
            "partials/run_progress.html",
            {"run": run},
        )
