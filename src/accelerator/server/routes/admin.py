"""Administrator pricing configuration and the audit trail."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel

from accelerator.intake.uploads import BoundedUploadRoute
from accelerator.runtime.audit import AuditEventPage
from accelerator.server.dependencies import run_service
from etl_migration_core.contracts.spi import PricingDiscountProfile, PricingProviderInfo

router = APIRouter(route_class=BoundedUploadRoute)


class OrgPricingConfigResponse(BaseModel):
    enabled: bool
    is_customized: bool
    active_profile: PricingDiscountProfile
    org_profile: PricingDiscountProfile
    installed_org_plugins: list[PricingProviderInfo]


@router.get("/api/admin/pricing", response_model=OrgPricingConfigResponse)
def get_admin_pricing() -> OrgPricingConfigResponse:
    """Return active Azure Retail / organization pricing configuration and installed plugins."""
    service = run_service()
    return OrgPricingConfigResponse(
        enabled=service.feature_flags().org_pricing_discounts,
        is_customized=service.has_custom_org_pricing(),
        active_profile=service.active_pricing_profile(),
        org_profile=service.org_pricing_profile(),
        installed_org_plugins=[
            info
            for provider in service.pricing_registry.org_providers()
            if (info := service.pricing_registry.info_of(provider)) is not None
        ],
    )


@router.put("/api/admin/pricing", response_model=OrgPricingConfigResponse)
def update_admin_pricing(
    profile: PricingDiscountProfile,
) -> OrgPricingConfigResponse:
    """Persist custom organization pricing and discount overrides."""
    run_service().update_org_pricing_profile(profile)
    return get_admin_pricing()


@router.delete("/api/admin/pricing", response_model=OrgPricingConfigResponse)
def reset_admin_pricing() -> OrgPricingConfigResponse:
    """Clear custom organization pricing overrides and restore plugin/Azure Retail defaults."""
    run_service().reset_org_pricing_profile()
    return get_admin_pricing()


@router.get("/api/admin/audit", response_model=AuditEventPage)
def list_audit_events(
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditEventPage:
    """Return the append-only audit trail newest-first."""
    return run_service().audit_events(limit=limit, offset=offset)
