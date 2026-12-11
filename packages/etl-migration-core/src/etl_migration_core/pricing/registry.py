"""Pluggable pricing provider registry with built-in Azure Retail list pricing."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from importlib.metadata import entry_points

from etl_migration_core.contracts.spi import (
    IR_SPI_VERSION,
    PricingDiscountProfile,
    PricingProvider,
    PricingProviderInfo,
)
from etl_migration_core.plugins import (
    EntryPointProvenance,
    PluginErrorMode,
    PluginLoadResult,
    effective_plugin_allowlist,
    require_compatible_spi,
)

PRICING_ENTRY_POINT_GROUP = "etl_migration.pricing"
BUILTIN_ORIGIN = "builtin"
AZURE_RETAIL_PROVIDER_ID = "azure-retail-list"

AZURE_RETAIL_PRICING_PROFILE = PricingDiscountProfile(
    provider_id=AZURE_RETAIL_PROVIDER_ID,
    display_name="Azure Retail List Pricing",
    pricing_basis="Azure Retail list",
    region="westeurope",
    currency="USD",
    is_org_discount=False,
    fabric_payg_cu_month_usd=160.60,
    fabric_1y_cu_month_usd=95.50,
    fabric_payg_list_cu_hour_usd=0.22,
    fabric_1y_list_cu_term_usd=1146.0,
    dbu_list_unit_rate_usd=0.30,
    dbu_discount=0.0,
    vm_payg_discount=0.0,
    vm_ri_discount=0.0,
)


class AzureRetailPricingProvider:
    """Built-in public Azure Retail list pricing provider (0% org discount)."""

    spi_version = IR_SPI_VERSION
    provider_id = AZURE_RETAIL_PROVIDER_ID
    display_name = "Azure Retail List Pricing"
    provider_version = "1.0.0"

    def info(self) -> PricingProviderInfo:
        return PricingProviderInfo(
            provider_id=self.provider_id,
            display_name=self.display_name,
            provider_version=self.provider_version,
            pricing_basis=AZURE_RETAIL_PRICING_PROFILE.pricing_basis,
            region=AZURE_RETAIL_PRICING_PROFILE.region,
            currency=AZURE_RETAIL_PRICING_PROFILE.currency,
            is_org_discount=False,
            description=(
                "Built-in public Azure Retail list rates for Microsoft Fabric "
                "and Azure Databricks compute (West Europe, USD, 0% discount)."
            ),
        )

    def pricing_profile(self) -> PricingDiscountProfile:
        return AZURE_RETAIL_PRICING_PROFILE


class PricingProviderRegistry:
    """Register built-in Azure Retail and optional organization discount plugins."""

    def __init__(self, providers: Iterable[PricingProvider] = ()) -> None:
        self._providers: dict[str, PricingProvider] = {}
        self._origins: dict[str, str] = {}
        self._plugin_results: list[PluginLoadResult] = []
        for provider in providers:
            self.register(provider)

    @property
    def providers(self) -> tuple[PricingProvider, ...]:
        """Return registered pricing providers in deterministic ID order."""
        return tuple(self._providers[key] for key in sorted(self._providers))

    @property
    def plugin_results(self) -> tuple[PluginLoadResult, ...]:
        return tuple(self._plugin_results)

    def origin_of(self, provider_id: str) -> str:
        return self._origins[provider_id]

    def get(self, provider_id: str) -> PricingProvider | None:
        return self._providers.get(provider_id)

    def org_providers(self) -> tuple[PricingProvider, ...]:
        """Return installed organization-specific discount providers."""
        return tuple(
            provider
            for provider in self.providers
            if provider.info().is_org_discount
        )

    def register(
        self, provider: PricingProvider, *, origin: str = BUILTIN_ORIGIN
    ) -> None:
        """Register one unique pricing provider after SPI and metadata validation."""
        require_compatible_spi(provider, f"pricing provider {type(provider).__name__}")
        if not isinstance(provider, PricingProvider):
            raise ValueError(
                f"pricing provider {type(provider).__name__} does not implement PricingProvider"
            )
        identity = provider.provider_id.strip()
        if not identity:
            raise ValueError("pricing provider identity is required")
        if identity in self._providers:
            raise ValueError(f"duplicate pricing provider identity: {identity}")
        info = provider.info()
        profile = provider.pricing_profile()
        if info.provider_id != identity or profile.provider_id != identity:
            raise ValueError(
                f"pricing provider {identity!r} returned inconsistent provider_id"
            )
        self._providers[identity] = provider
        self._origins[identity] = origin

    def load_entry_points(
        self,
        group: str = PRICING_ENTRY_POINT_GROUP,
        *,
        allowlist: Collection[str] | None = None,
        on_error: PluginErrorMode = "raise",
    ) -> int:
        """Discover external pricing plugins via importlib.metadata."""
        loaded = 0
        for ep in sorted(entry_points(group=group), key=lambda item: item.name):
            provenance = EntryPointProvenance.of(ep, group)
            if allowlist is not None and ep.name not in allowlist:
                self._plugin_results.append(
                    provenance.skipped("not in the plugin allowlist")
                )
                continue
            try:
                factory = ep.load()
                provider = factory() if callable(factory) else factory
                self.register(provider, origin=f"plugin:{ep.name}")
            except Exception as error:
                if on_error == "raise":
                    raise
                self._plugin_results.append(provenance.failed(error))
                continue
            self._plugin_results.append(provenance.loaded(provider.provider_id))
            loaded += 1
        return loaded


def create_default_pricing_registry(
    *,
    load_entry_points: bool = True,
    allowlist: Collection[str] | None = None,
    plugin_errors: PluginErrorMode = "record",
) -> PricingProviderRegistry:
    """Create a pricing registry seeded with public Azure Retail list pricing."""
    registry = PricingProviderRegistry((AzureRetailPricingProvider(),))
    if load_entry_points:
        registry.load_entry_points(
            allowlist=effective_plugin_allowlist(allowlist),
            on_error=plugin_errors,
        )
    return registry


def resolve_active_pricing_profile(
    *,
    use_org_discounts: bool = False,
    provider_id: str | None = None,
    registry: PricingProviderRegistry | None = None,
) -> PricingDiscountProfile:
    """Resolve the active pricing profile: Azure Retail list or an org discount plugin."""
    if not use_org_discounts:
        return AZURE_RETAIL_PRICING_PROFILE
    effective_registry = (
        create_default_pricing_registry() if registry is None else registry
    )
    if provider_id:
        selected = effective_registry.get(provider_id)
        if selected is not None:
            return selected.pricing_profile()
    org_plugins = effective_registry.org_providers()
    if org_plugins:
        return org_plugins[0].pricing_profile()
    return AZURE_RETAIL_PRICING_PROFILE
