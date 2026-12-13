"""Administrator pages: feature flags and organization pricing."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from accelerator import __version__
from accelerator.runtime.features import FEATURE_DEFINITIONS, FeatureFlags
from accelerator.runtime.runs import RunService
from accelerator.ui.dependencies import UIDependencies
from accelerator.ui.templating import templates
from etl_migration_core.contracts.spi import PricingDiscountProfile


def _feature_rows(service: RunService) -> list[dict[str, object]]:
    flags = service.feature_flags()
    return [
        {
            "key": feature.key,
            "name": feature.name,
            "description": feature.description,
            "impact": feature.impact,
            "enabled": flags.is_enabled(feature.key),
        }
        for feature in FEATURE_DEFINITIONS
    ]


def _admin_features_context(
    request: Request,
    service: RunService,
    *,
    org_pricing: PricingDiscountProfile | None = None,
    pricing_saved: bool = False,
    pricing_reset: bool = False,
    pricing_error: str | None = None,
) -> dict[str, object]:
    return {
        "version": __version__,
        "csrf_token": getattr(request.app.state, "csrf_token", ""),
        "feature_rows": _feature_rows(service),
        "active_pricing": service.active_pricing_profile(),
        "org_pricing": (
            org_pricing if org_pricing is not None else service.org_pricing_profile()
        ),
        "has_custom_org_pricing": service.has_custom_org_pricing(),
        "org_pricing_enabled": service.feature_flags().org_pricing_discounts,
        "org_pricing_providers": [
            provider.info() for provider in service.pricing_registry.org_providers()
        ],
        "pricing_saved": pricing_saved,
        "pricing_reset": pricing_reset,
        "pricing_error": pricing_error,
    }


def register(router: APIRouter, deps: UIDependencies) -> None:
    """Add the administration pages to ``router``."""

    @router.get("/ui/admin/features", response_class=HTMLResponse)
    def ui_feature_admin(
        request: Request,
        pricing_saved: bool = False,
        pricing_reset: bool = False,
        pricing_error: str | None = None,
    ) -> HTMLResponse:
        service = deps.get_run_service()
        response = templates.TemplateResponse(
            request,
            "admin_base.html",
            _admin_features_context(
                request,
                service,
                pricing_saved=pricing_saved,
                pricing_reset=pricing_reset,
                pricing_error=pricing_error,
            ),
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.post("/ui/admin/features")
    async def ui_update_features(request: Request) -> Response:
        form = await request.form()
        flags = FeatureFlags.model_validate(
            {
                feature.key: str(form.get(feature.key, "")).casefold()
                in {"1", "true", "yes", "on"}
                for feature in FEATURE_DEFINITIONS
            }
        )
        deps.get_run_service().update_feature_flags(flags)
        return Response(status_code=204, headers={"HX-Redirect": "/ui/admin/features"})

    @router.post("/ui/admin/pricing")
    async def ui_update_org_pricing(request: Request) -> Response:
        service = deps.get_run_service()
        form = await request.form()
        current = service.org_pricing_profile()
        try:
            display_name = str(form.get("display_name") or "").strip() or current.display_name
            pricing_basis = str(form.get("pricing_basis") or "").strip() or current.pricing_basis
            fabric_payg_cu = float(str(form.get("fabric_payg_cu_month_usd") or "").strip())
            fabric_1y_cu = float(str(form.get("fabric_1y_cu_month_usd") or "").strip())
            dbu_pct = float(str(form.get("dbu_discount_pct") or "0").strip())
            vm_payg_pct = float(str(form.get("vm_payg_discount_pct") or "0").strip())
            vm_ri_pct = float(str(form.get("vm_ri_discount_pct") or "0").strip())
            if fabric_payg_cu < 0 or fabric_1y_cu < 0:
                raise ValueError("Fabric CU monthly rates must be zero or positive.")
            for label, pct in (
                ("DBU discount", dbu_pct),
                ("VM PAYG discount", vm_payg_pct),
                ("VM 1Y/3Y RI discount", vm_ri_pct),
            ):
                if not 0 <= pct <= 100:
                    raise ValueError(f"{label} must be between 0 and 100%.")
            updated = current.model_copy(
                update={
                    "display_name": display_name[:128],
                    "pricing_basis": pricing_basis[:64],
                    "is_org_discount": True,
                    "fabric_payg_cu_month_usd": round(fabric_payg_cu, 4),
                    "fabric_1y_cu_month_usd": round(fabric_1y_cu, 4),
                    "dbu_discount": round(dbu_pct / 100.0, 6),
                    "vm_payg_discount": round(vm_payg_pct / 100.0, 6),
                    "vm_ri_discount": round(vm_ri_pct / 100.0, 6),
                }
            )
            service.update_org_pricing_profile(updated)
        except ValueError as error:
            return templates.TemplateResponse(
                request,
                "admin_base.html",
                _admin_features_context(
                    request,
                    service,
                    org_pricing=current,
                    pricing_error=str(error),
                ),
                status_code=422,
            )
        return Response(
            status_code=204,
            headers={"HX-Redirect": "/ui/admin/features?pricing_saved=true"},
        )

    @router.post("/ui/admin/pricing/reset")
    def ui_reset_org_pricing() -> Response:
        deps.get_run_service().reset_org_pricing_profile()
        return Response(
            status_code=204,
            headers={"HX-Redirect": "/ui/admin/features?pricing_reset=true"},
        )
