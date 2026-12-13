"""Pluggable pricing provider registry with built-in Azure Retail list pricing."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from contextlib import AbstractContextManager
from importlib.metadata import entry_points
from typing import Literal

from pydantic import BaseModel, ConfigDict

from etl_migration_core.contracts.manifest import ExtensionManifest
from etl_migration_core.contracts.spi import (
    IR_SPI_VERSION,
    PricingDiscountProfile,
    PricingProvider,
    PricingProviderInfo,
)
from etl_migration_core.plugins import (
    EntryPointProvenance,
    ExtensionFaultError,
    PluginErrorMode,
    PluginLoadResult,
    RegistryFrozenError,
    effective_plugin_allowlist,
    fault_detail,
    guard_extension,
    load_extensions,
    manifest_for,
    require_compatible_spi,
    require_protocol,
)

PRICING_ENTRY_POINT_GROUP = "etl_migration.pricing"
BUILTIN_ORIGIN = "builtin"
AZURE_RETAIL_PROVIDER_ID = "azure-retail-list"

PricingStage = Literal["describe", "pricing_profile"]


class UnknownPricingProviderError(KeyError):
    """Raised when an explicitly requested pricing provider ID is not registered."""


class PricingProviderFaultError(ExtensionFaultError):
    """A pricing provider raised an unexpected exception or returned invalid metadata."""

    stage: PricingStage

    def __init__(self, provider_id: str, stage: PricingStage, detail: str) -> None:
        super().__init__(
            f"Pricing provider {provider_id!r} faulted during {stage}: {detail}",
            kind="pricing",
            extension_id=provider_id,
            stage=stage,
            detail=detail,
        )
        self.provider_id = provider_id


def pricing_provider_manifest(
    provider: PricingProvider, provenance: EntryPointProvenance | None = None
) -> ExtensionManifest:
    """Describe a validated pricing provider."""
    return manifest_for(
        provider,
        kind="pricing",
        extension_id=provider.provider_id.strip(),
        provider_version=provider.provider_version,
        capabilities=("pricing_profile",),
        provenance=provenance,
    )


class PricingProviderFault(BaseModel):
    """One registered pricing provider excluded at runtime and why."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: str
    stage: PricingStage
    detail: str


def _guard(identity: str, stage: PricingStage) -> AbstractContextManager[None]:
    """Every exception from a pricing provider is a fault, including ValueError."""
    return guard_extension(
        lambda error: PricingProviderFaultError(identity, stage, fault_detail(error)),
        passthrough=(),
    )


def _call_info(provider: PricingProvider, identity: str) -> PricingProviderInfo:
    with _guard(identity, "describe"):
        info = provider.info()
    if not isinstance(info, PricingProviderInfo) or info.provider_id != identity:
        raise PricingProviderFaultError(
            identity, "describe", "returned inconsistent provider metadata"
        )
    return info


def _call_profile(provider: PricingProvider, identity: str) -> PricingDiscountProfile:
    with _guard(identity, "pricing_profile"):
        profile = provider.pricing_profile()
    if not isinstance(profile, PricingDiscountProfile) or profile.provider_id != identity:
        raise PricingProviderFaultError(
            identity, "pricing_profile", "returned an inconsistent pricing profile"
        )
    return profile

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
        self._faults: dict[tuple[str, PricingStage], PricingProviderFault] = {}
        self._frozen = False
        for provider in providers:
            self.register(provider)

    @property
    def frozen(self) -> bool:
        """Return True once ``freeze`` was called; registration is then rejected."""
        return self._frozen

    def freeze(self) -> PricingProviderRegistry:
        """Reject later registrations so the loaded provider set cannot change."""
        self._frozen = True
        return self

    @property
    def manifests(self) -> tuple[ExtensionManifest, ...]:
        """Describe every registered provider, with distribution provenance for plugins."""
        loaded = {
            result.provides: result.manifest
            for result in self._plugin_results
            if result.status == "loaded" and result.manifest is not None
        }
        return tuple(
            loaded.get(identity) or pricing_provider_manifest(self._providers[identity])
            for identity in sorted(self._providers)
        )

    @property
    def providers(self) -> tuple[PricingProvider, ...]:
        """Return registered pricing providers in deterministic ID order."""
        return tuple(self._providers[key] for key in sorted(self._providers))

    @property
    def plugin_results(self) -> tuple[PluginLoadResult, ...]:
        return tuple(self._plugin_results)

    @property
    def faults(self) -> tuple[PricingProviderFault, ...]:
        """Return providers that faulted after registration and were skipped."""
        return tuple(self._faults[key] for key in sorted(self._faults))

    def origin_of(self, provider_id: str) -> str:
        return self._origins[provider_id]

    def get(self, provider_id: str) -> PricingProvider | None:
        return self._providers.get(provider_id)

    def require(self, provider_id: str) -> PricingProvider:
        """Return an explicitly requested provider or raise ``UnknownPricingProviderError``."""
        provider = self._providers.get(provider_id.strip())
        if provider is None:
            raise UnknownPricingProviderError(
                f"pricing provider is not registered: {provider_id}"
            )
        return provider

    def info_of(self, provider: PricingProvider) -> PricingProviderInfo | None:
        """Return validated provider metadata, recording a fault instead of raising."""
        try:
            return _call_info(provider, self._identity_of(provider))
        except PricingProviderFaultError as error:
            self._record(error)
            return None

    def profile_of(self, provider: PricingProvider) -> PricingDiscountProfile | None:
        """Return a validated pricing profile, recording a fault instead of raising."""
        try:
            return _call_profile(provider, self._identity_of(provider))
        except PricingProviderFaultError as error:
            self._record(error)
            return None

    def org_providers(self) -> tuple[PricingProvider, ...]:
        """Return installed organization discount providers whose metadata and profile load.

        A provider that faults is recorded in ``faults`` and skipped so one broken plugin
        cannot break pricing resolution or the admin pricing views.
        """
        org: list[PricingProvider] = []
        for provider in self.providers:
            info = self.info_of(provider)
            if info is None or not info.is_org_discount:
                continue
            if self.profile_of(provider) is not None:
                org.append(provider)
        return tuple(org)

    def _identity_of(self, provider: PricingProvider) -> str:
        for identity, registered in self._providers.items():
            if registered is provider:
                return identity
        return str(getattr(provider, "provider_id", "")).strip()

    def _record(self, error: PricingProviderFaultError) -> None:
        self._faults[(error.provider_id, error.stage)] = PricingProviderFault(
            provider_id=error.provider_id, stage=error.stage, detail=error.detail
        )

    def register(
        self, provider: PricingProvider, *, origin: str = BUILTIN_ORIGIN
    ) -> None:
        """Register one unique pricing provider after SPI and metadata validation."""
        label = f"pricing provider {type(provider).__name__}"
        if self._frozen:
            raise RegistryFrozenError(f"cannot register {label}: the pricing registry is frozen")
        require_compatible_spi(provider, label)
        require_protocol(provider, PricingProvider, label)
        identity = provider.provider_id.strip()
        if not identity:
            raise ValueError("pricing provider identity is required")
        if identity in self._providers:
            raise ValueError(f"duplicate pricing provider identity: {identity}")
        _call_info(provider, identity)
        _call_profile(provider, identity)
        self._providers[identity] = provider
        self._origins[identity] = origin

    def load_entry_points(
        self,
        group: str = PRICING_ENTRY_POINT_GROUP,
        *,
        allowlist: Collection[str] | None = None,
        on_error: PluginErrorMode = "raise",
        mode: str | None = None,
        freeze: bool = False,
    ) -> int:
        """Discover external pricing plugins via importlib.metadata.

        Same policy and isolation semantics as the source and target registries.
        """
        if self._frozen:
            raise RegistryFrozenError("cannot load entry points: the pricing registry is frozen")

        def register(provider: PricingProvider, origin: str) -> str:
            self.register(provider, origin=origin)
            return provider.provider_id.strip()

        report = load_extensions(
            group,
            "pricing",
            PricingProvider,
            register=register,
            describe=pricing_provider_manifest,
            allowlist=allowlist,
            mode=mode,
            on_error=on_error,
            entry_points=entry_points,
        )
        self._plugin_results.extend(report.results)
        if freeze:
            self.freeze()
        return report.loaded


def create_default_pricing_registry(
    *,
    load_entry_points: bool = True,
    allowlist: Collection[str] | None = None,
    plugin_errors: PluginErrorMode = "record",
    plugin_mode: str | None = None,
) -> PricingProviderRegistry:
    """Create a pricing registry seeded with public Azure Retail list pricing.

    A registry that loaded entry points is frozen.
    """
    registry = PricingProviderRegistry((AzureRetailPricingProvider(),))
    if load_entry_points:
        registry.load_entry_points(
            allowlist=effective_plugin_allowlist(allowlist),
            on_error=plugin_errors,
            mode=plugin_mode,
            freeze=True,
        )
    return registry


def resolve_active_pricing_profile(
    *,
    use_org_discounts: bool = False,
    provider_id: str | None = None,
    registry: PricingProviderRegistry | None = None,
) -> PricingDiscountProfile:
    """Resolve the active pricing profile: Azure Retail list or an org discount plugin.

    An explicitly requested ``provider_id`` never falls back silently: a missing provider
    raises ``UnknownPricingProviderError`` and a faulting one ``PricingProviderFaultError``.
    Without an explicit request, faulting org plugins are recorded in ``registry.faults``
    and skipped, falling back to the next org plugin or Azure Retail list pricing.
    """
    if not use_org_discounts:
        return AZURE_RETAIL_PRICING_PROFILE
    effective_registry = (
        create_default_pricing_registry() if registry is None else registry
    )
    if provider_id:
        selected = effective_registry.require(provider_id)
        return _call_profile(selected, provider_id.strip())
    for provider in effective_registry.org_providers():
        profile = effective_registry.profile_of(provider)
        if profile is not None:
            return profile
    return AZURE_RETAIL_PRICING_PROFILE
