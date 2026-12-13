"""Tests for the optional etl-pricing-org plugin package."""

from __future__ import annotations

import pytest

from etl_migration_core.contracts.spi import (
    IR_SPI_VERSION,
    PricingDiscountProfile,
    PricingProvider,
    PricingProviderInfo,
)
from etl_migration_core.pricing import (
    AZURE_RETAIL_PRICING_PROFILE,
    AZURE_RETAIL_PROVIDER_ID,
    AzureRetailPricingProvider,
    PricingProviderRegistry,
    resolve_active_pricing_profile,
)
from etl_migration_core.pricing.registry import (
    PricingProviderFaultError,
    UnknownPricingProviderError,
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


class _FlakyOrgPricing:
    """Org pricing plugin that registers cleanly and faults on demand afterwards."""

    spi_version = IR_SPI_VERSION
    provider_id = "aaa-flaky-org"
    display_name = "Flaky Org"
    provider_version = "1.0.0"

    def __init__(self) -> None:
        self.fail_info = False
        self.fail_profile = False

    def info(self) -> PricingProviderInfo:
        if self.fail_info:
            raise RuntimeError("info backend down")
        return OrgPricingProvider().info().model_copy(update={"provider_id": self.provider_id})

    def pricing_profile(self) -> PricingDiscountProfile:
        if self.fail_profile:
            raise RuntimeError("profile backend down")
        return ORG_PRICING_PROFILE.model_copy(update={"provider_id": self.provider_id})


@pytest.mark.parametrize("stage", ["describe", "pricing_profile"])
def test_faulting_org_plugin_is_recorded_and_skipped(stage: str) -> None:
    flaky = _FlakyOrgPricing()
    registry = PricingProviderRegistry((flaky, OrgPricingProvider()))
    flaky.fail_info = stage == "describe"
    flaky.fail_profile = stage == "pricing_profile"

    assert registry.org_providers() == (registry.get("org"),)
    assert (
        resolve_active_pricing_profile(use_org_discounts=True, registry=registry)
        == ORG_PRICING_PROFILE
    )
    assert [(fault.provider_id, fault.stage) for fault in registry.faults] == [
        ("aaa-flaky-org", stage)
    ]
    assert "backend down" in registry.faults[0].detail


def test_explicit_pricing_provider_never_falls_back_silently() -> None:
    flaky = _FlakyOrgPricing()
    registry = PricingProviderRegistry((AzureRetailPricingProvider(), flaky))
    with pytest.raises(UnknownPricingProviderError, match="not registered: missing"):
        resolve_active_pricing_profile(
            use_org_discounts=True, provider_id="missing", registry=registry
        )
    flaky.fail_profile = True
    with pytest.raises(PricingProviderFaultError, match="profile backend down"):
        resolve_active_pricing_profile(
            use_org_discounts=True, provider_id="aaa-flaky-org", registry=registry
        )
    assert (
        resolve_active_pricing_profile(
            use_org_discounts=True, provider_id=AZURE_RETAIL_PROVIDER_ID, registry=registry
        )
        == AZURE_RETAIL_PRICING_PROFILE
    )


def test_pricing_plugin_faulting_at_registration_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = _FlakyOrgPricing()
    broken.fail_info = True

    class _EntryPoint:
        name = "broken"
        value = "broken:Plugin"
        dist = None

        def load(self) -> object:
            return broken

    monkeypatch.setattr(
        "etl_migration_core.pricing.registry.entry_points", lambda group: [_EntryPoint()]
    )
    registry = PricingProviderRegistry()
    assert registry.load_entry_points(on_error="record") == 0
    assert registry.plugin_results[0].status == "failed"
    assert "info backend down" in (registry.plugin_results[0].detail or "")
    with pytest.raises(PricingProviderFaultError):
        registry.load_entry_points(on_error="raise")
