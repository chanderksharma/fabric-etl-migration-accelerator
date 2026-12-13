"""Fabric capacity planning pages."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from accelerator.ui.dependencies import UIDependencies
from accelerator.ui.templating import templates
from accelerator.ui.viewmodels import (
    normalize_business_domain,
    projected_sku_label,
    resolve_active_run,
    safe_capacity,
    safe_source_capacity,
)
from etl_target_fabric.capacity.model import (
    CapacityPortfolioEstimate,
    CapacitySettings,
    CapacityUpdate,
    CapacityWorkflowInput,
)


def register(router: APIRouter, deps: UIDependencies) -> None:
    """Add the capacity pages to ``router``."""

    @router.get("/ui/capacity", response_class=HTMLResponse)
    def ui_capacity(
        request: Request,
        run_id: str | None = None,
        business_domain: str = "",
    ) -> HTMLResponse:
        deps.require_feature("capacity_planning")
        service = deps.get_run_service()
        run = resolve_active_run(service, run_id)
        business_domain = normalize_business_domain(run, business_domain)
        estimate: CapacityPortfolioEstimate | None = None
        source_estimates = safe_source_capacity(service, run, business_domain)
        error: str | None = None
        if run and run.status == "completed" and not source_estimates:
            try:
                estimate = service.get_capacity(run.id, business_domain)
            except (KeyError, ValueError) as exc:
                error = str(exc)
        return templates.TemplateResponse(
            request,
            "partials/capacity.html",
            {
                "run": run,
                "estimate": estimate,
                "source_estimates": source_estimates,
                "projected_sku": projected_sku_label(estimate),
                "error": error,
                "saved_notice": None,
                "business_domain": business_domain,
            },
        )

    @router.post("/ui/capacity", response_class=HTMLResponse)
    async def ui_update_capacity(request: Request) -> HTMLResponse:
        deps.require_feature("capacity_planning")
        form = await request.form()
        run_id = str(form.get("run_id", "")).strip()
        business_domain = str(form.get("business_domain", "")).strip()
        service = deps.get_run_service()
        run = service.get_run(run_id)
        estimate: CapacityPortfolioEstimate | None = None
        source_estimates = safe_source_capacity(service, run, business_domain)
        error: str | None = None
        saved_notice: str | None = None
        if run is not None and not source_estimates:
            try:
                current = service.get_capacity(run.id, business_domain)
                users = max(0, int(str(form.get("active_users_per_day", "1") or "0")))
                days = int(str(form.get("days_per_month", current.settings.days_per_month)))
                util = float(
                    str(form.get("target_utilization", current.settings.target_utilization))
                )
                burst = int(
                    str(form.get("burst_window_minutes", current.settings.burst_window_minutes))
                )
                peak_overlap = float(
                    str(
                        form.get(
                            "peak_concurrency_percent",
                            current.settings.peak_concurrency_percent,
                        )
                    )
                )
                billing_raw = str(
                    form.get("spark_billing_mode", current.settings.spark_billing_mode)
                )
                billing: Literal["capacity", "autoscale"] = (
                    "autoscale" if billing_raw == "autoscale" else "capacity"
                )
                updated_settings = CapacitySettings(
                    **{
                        **current.settings.model_dump(),
                        "days_per_month": days,
                        "target_utilization": util,
                        "active_users_per_day": users,
                        "peak_concurrent_users": users,
                        "burst_window_minutes": burst,
                        "peak_concurrency_percent": peak_overlap,
                        "spark_billing_mode": billing,
                    }
                )
                wf_inputs: list[CapacityWorkflowInput] = []
                for idx in range(len(current.workflows)):
                    path_val = form.get(f"wf_path_{idx}")
                    if path_val is None:
                        continue
                    refresh_val = int(
                        str(
                            form.get(
                                f"wf_refresh_{idx}",
                                current.workflows[idx].refresh_interval_minutes,
                            )
                        )
                    )
                    rows_val = int(
                        str(
                            form.get(
                                f"wf_rows_{idx}",
                                current.workflows[idx].source_rows_per_run,
                            )
                        )
                    )
                    vcores_raw = form.get(f"wf_vcores_{idx}")
                    vcores_val = (
                        int(str(vcores_raw))
                        if vcores_raw is not None and str(vcores_raw).strip()
                        else current.workflows[idx].spark_vcores
                    )
                    rt_raw = form.get(f"wf_runtime_{idx}")
                    rt_val = (
                        int(str(rt_raw).strip())
                        if rt_raw is not None and str(rt_raw).strip()
                        else None
                    )
                    wf_inputs.append(
                        CapacityWorkflowInput(
                            workflow_path=str(path_val),
                            refresh_interval_minutes=refresh_val,
                            source_rows_per_run=rows_val,
                            spark_vcores=vcores_val,
                            notebook_runtime_seconds=rt_val,
                            confirmed=True,
                        )
                    )
                estimate = service.update_capacity(
                    run.id,
                    CapacityUpdate(inputs=wf_inputs, settings=updated_settings),
                    business_domain,
                )
                saved_notice = (
                    f"Saved and recalculated capacity across {len(wf_inputs)} workflow(s)."
                    if wf_inputs
                    else "Updated portfolio capacity settings."
                )
            except (KeyError, ValueError) as exc:
                error = str(exc)
                estimate = safe_capacity(service, run, business_domain)
        return templates.TemplateResponse(
            request,
            "partials/capacity.html",
            {
                "run": run,
                "estimate": estimate,
                "source_estimates": source_estimates,
                "projected_sku": projected_sku_label(estimate),
                "error": error,
                "saved_notice": saved_notice,
                "business_domain": business_domain,
            },
        )
