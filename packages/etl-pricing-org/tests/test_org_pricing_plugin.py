"""Tests for the optional etl-pricing-org plugin package."""

from __future__ import annotations

from etl_migration_core.contracts.spi import PricingProvider
from etl_migration_core.pricing import (
    AZURE_RETAIL_PRICING_PROFILE,
    PricingProviderRegistry,
    resolve_active_pricing_profile,
)
from etl_pricing_org import ORG_PRICING_PROFILE, OrgPricingProvider


def test_org_pricing_provider_conforms_to_spi_and_computes_net_rates() -> None:
    provider = OrgPricingProvider()
    assert isinstance(provider, PricingProvider)
    info = provider.info()
    assert info.provider_id == "org"
    assert info.is_org_discount is True
    assert info.pricing_basis == "Org net"

    profile = provider.pricing_profile()
    assert profile == ORG_PRICING_PROFILE
    sku_prices = profile.fabric_sku_monthly_prices((2, 4, 32, 64))
    assert sku_prices["F2"] == (191.0, 99.32)
    assert sku_prices["F4"] == (382.0, 198.64)
    assert sku_prices["F32"] == (3056.0, 1589.12)
    assert sku_prices["F64"] == (6112.0, 3178.24)
    assert profile.dbu_discount == 0.496
    assert profile.vm_payg_discount == 0.38
    assert profile.vm_ri_discount == 0.15


def test_pricing_resolution_switches_cleanly_between_azure_list_and_org_plugin() -> None:
    registry = PricingProviderRegistry((OrgPricingProvider(),))
    assert (
        resolve_active_pricing_profile(use_org_discounts=False, registry=registry)
        == AZURE_RETAIL_PRICING_PROFILE
    )
    assert (
        resolve_active_pricing_profile(use_org_discounts=True, registry=registry)
        == ORG_PRICING_PROFILE
    )
    empty_registry = PricingProviderRegistry()
    assert (
        resolve_active_pricing_profile(use_org_discounts=True, registry=empty_registry)
        == AZURE_RETAIL_PRICING_PROFILE
    )
