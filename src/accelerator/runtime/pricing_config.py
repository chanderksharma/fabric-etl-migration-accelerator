"""Azure Retail list pricing and administrator-customized organization pricing."""

from __future__ import annotations

from accelerator.runtime.audit import AuditLog
from accelerator.runtime.feature_flag_service import FeatureFlagService
from accelerator.runtime.repository import RunRepository
from etl_migration_core.contracts.spi import PricingDiscountProfile
from etl_migration_core.pricing import (
    AZURE_RETAIL_PRICING_PROFILE,
    PricingProviderRegistry,
    resolve_active_pricing_profile,
)


class PricingConfigService:
    """Resolve the active pricing profile and persist organization overrides."""

    def __init__(
        self,
        repository: RunRepository,
        registry: PricingProviderRegistry,
        audit: AuditLog,
        flags: FeatureFlagService,
    ) -> None:
        self._repository = repository
        self._registry = registry
        self._audit = audit
        self._flags = flags

    def default_org_pricing_profile(self) -> PricingDiscountProfile:
        """Return the base org pricing profile from an installed plugin or Azure Retail defaults."""
        for provider in self._registry.org_providers():
            profile = self._registry.profile_of(provider)
            if profile is not None:
                return profile
        return AZURE_RETAIL_PRICING_PROFILE.model_copy(
            update={
                "provider_id": "org",
                "display_name": "Organization Commercial Pricing",
                "pricing_basis": "Org net",
                "is_org_discount": True,
            }
        )

    def has_custom_org_pricing(self) -> bool:
        """Return whether an administrator has persisted custom org pricing overrides."""
        return self._repository.org_pricing_json() is not None

    def org_pricing_profile(self) -> PricingDiscountProfile:
        """Return the effective org pricing profile (saved override or plugin/list default)."""
        saved = self._repository.org_pricing_json()
        if saved is not None:
            return PricingDiscountProfile.model_validate_json(saved)
        return self.default_org_pricing_profile()

    def update_org_pricing_profile(
        self, profile: PricingDiscountProfile
    ) -> PricingDiscountProfile:
        """Persist administrator-customized organization pricing and discount overrides."""
        normalized = profile.model_copy(update={"is_org_discount": True})
        self._repository.save_org_pricing(normalized.model_dump_json())
        self._audit.record(
            "pricing.update",
            details={
                "provider_id": normalized.provider_id,
                "pricing_basis": normalized.pricing_basis,
                "region": normalized.region,
                "currency": normalized.currency,
            },
        )
        return normalized

    def reset_org_pricing_profile(self) -> PricingDiscountProfile:
        """Clear saved org pricing overrides and revert to the plugin/Azure Retail default."""
        self._repository.delete_org_pricing()
        self._audit.record("pricing.reset")
        return self.default_org_pricing_profile()

    def active_pricing_profile(self) -> PricingDiscountProfile:
        """Resolve Azure Retail list pricing or the active org discount profile."""
        if not self._flags.feature_flags().org_pricing_discounts:
            return AZURE_RETAIL_PRICING_PROFILE
        if self.has_custom_org_pricing():
            return self.org_pricing_profile()
        return resolve_active_pricing_profile(use_org_discounts=True, registry=self._registry)
