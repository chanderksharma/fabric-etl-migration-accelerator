"""Migration plan and workflow inventory pages."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from accelerator.ui.dependencies import UIDependencies
from accelerator.ui.templating import templates
from accelerator.ui.viewmodels import (
    domain_assessments,
    normalize_business_domain,
    resolve_active_run,
    summarize_waves,
)


def register(router: APIRouter, deps: UIDependencies) -> None:
    """Add the migration plan pages to ``router``."""

    @router.get("/ui/plan", response_class=HTMLResponse)
    def ui_plan(
        request: Request,
        run_id: str | None = None,
        wave: str = "",
        q: str = "",
        target: str = "",
        complexity: str = "",
        business_domain: str = "",
    ) -> HTMLResponse:
        deps.require_feature("migration_plan")
        service = deps.get_run_service()
        run = resolve_active_run(service, run_id)
        business_domain = normalize_business_domain(run, business_domain)
        assessments = domain_assessments(run, business_domain)
        waves = summarize_waves(assessments)
        total_effort = round(sum(a.estimated_effort_days for a in assessments), 1)
        target_options = sorted({a.recommended_target for a in assessments})
        complexity_options = sorted({a.complexity_band for a in assessments})
        query = q.strip().casefold()
        filtered = [
            (idx, wf)
            for idx, wf in enumerate(assessments)
            if (not wave or wf.migration_wave == wave)
            and (not target or wf.recommended_target == target)
            and (not complexity or wf.complexity_band == complexity)
            and (
                not query
                or query
                in f"{wf.path} {wf.recommended_target} {wf.recommendation_reason}".casefold()
            )
        ]
        return templates.TemplateResponse(
            request,
            "partials/migration_plan.html",
            {
                "run": run,
                "waves": waves,
                "total_effort": total_effort,
                "selected_wave": wave,
                "q": q,
                "target": target,
                "complexity": complexity,
                "target_options": target_options,
                "complexity_options": complexity_options,
                "workflows": filtered,
                "technical_details_supported": (
                    service.feature_flags().technical_details
                    and service.supports_technical_details(run.id)
                    if run and run.status == "completed"
                    else False
                ),
                "feature_flags": service.feature_flags(),
                "business_domain": business_domain,
            },
        )

    @router.get("/ui/workflows", response_class=HTMLResponse)
    def ui_workflows(
        request: Request,
        run_id: str | None = None,
        q: str = "",
        wave: str = "",
        target: str = "",
        business_domain: str = "",
    ) -> HTMLResponse:
        service = deps.get_run_service()
        run = resolve_active_run(service, run_id)
        business_domain = normalize_business_domain(run, business_domain)
        filtered: list[tuple[int, object]] = []
        wave_options: list[str] = []
        target_options: list[str] = []
        if run and run.result:
            wave_options = sorted({a.migration_wave for a in run.result.assessments})
            target_options = sorted({a.recommended_target for a in run.result.assessments})
            query = q.strip().casefold()
            for idx, wf in enumerate(run.result.assessments):
                if business_domain and (wf.business_domain or "Unassigned") != business_domain:
                    continue
                if wave and wf.migration_wave != wave:
                    continue
                if target and wf.recommended_target != target:
                    continue
                if query:
                    haystack = " ".join(
                        [wf.path, wf.recommended_target, *[t.name for t in wf.tools]]
                    ).casefold()
                    if query not in haystack:
                        continue
                filtered.append((idx, wf))
        return templates.TemplateResponse(
            request,
            "partials/workflows.html",
            {
                "run": run,
                "workflows": filtered,
                "q": q,
                "wave": wave,
                "target": target,
                "wave_options": wave_options,
                "target_options": target_options,
                "business_domain": business_domain,
                "feature_flags": service.feature_flags(),
            },
        )
