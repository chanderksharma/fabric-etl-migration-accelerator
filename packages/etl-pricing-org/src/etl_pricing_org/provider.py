"""Organization commercial discount pricing provider plugin."""

from __future__ import annotations

from etl_migration_core.contracts.spi import (
    IR_SPI_VERSION,
    PricingDiscountProfile,
    PricingProviderInfo,
)

ORG_PROVIDER_ID = "org"

ORG_PRICING_PROFILE = PricingDiscountProfile(
    provider_id=ORG_PROVIDER_ID,
    display_name="Organization Commercial Pricing",
    pricing_basis="Org net",
    region="westeurope",
    currency="USD",
    is_org_discount=True,
    fabric_payg_cu_month_usd=95.50,
    fabric_1y_cu_month_usd=49.66,
    fabric_payg_list_cu_hour_usd=0.22,
    fabric_1y_list_cu_term_usd=1146.0,
    dbu_list_unit_rate_usd=0.30,
    dbu_discount=0.496,
    vm_payg_discount=0.38,
    vm_ri_discount=0.15,
)


class OrgPricingProvider:
    """Optional organization pricing plugin supplying negotiated commercial discounts."""

    spi_version = IR_SPI_VERSION
    provider_id = ORG_PROVIDER_ID
    display_name = "Organization Commercial Pricing"
    provider_version = "1.0.0"

    def info(self) -> PricingProviderInfo:
        return PricingProviderInfo(
            provider_id=self.provider_id,
            display_name=self.display_name,
            provider_version=self.provider_version,
            pricing_basis=ORG_PRICING_PROFILE.pricing_basis,
            region=ORG_PRICING_PROFILE.region,
            currency=ORG_PRICING_PROFILE.currency,
            is_org_discount=True,
            description=(
                "Optional organization net discount profile applied over built-in "
                "Azure Retail list pricing (configurable in Feature Administration)."
            ),
        )

    def pricing_profile(self) -> PricingDiscountProfile:
        return ORG_PRICING_PROFILE
