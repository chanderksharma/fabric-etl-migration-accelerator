"""Typed, read-only view over installed source adapters and target providers."""

from __future__ import annotations

import logging
import threading
from collections.abc import Collection

from pydantic import BaseModel, ConfigDict

from etl_migration_core.contracts.ir import SourcePlatform
from etl_migration_core.contracts.manifest import ExtensionManifest
from etl_migration_core.contracts.spi import (
    Diagnostic,
    PricingProviderInfo,
    TargetPlatformInfo,
)
from etl_migration_core.plugins import PluginLoadResult
from etl_migration_core.pricing.registry import PricingProviderRegistry
from etl_migration_core.sources.base import (
    SourceCapacityAdapter,
    SourceCodeGenerationAdapter,
    SourceFabricDesignAdapter,
    SourceFileDiscoveryAdapter,
    SourceStreamProbeAdapter,
    SourceTechnicalDetailsAdapter,
)
from etl_migration_core.sources.registry import SourceAdapterRegistry
from etl_migration_core.targets.registry import TargetCatalog, TargetPlatformRegistry

_MAX_MESSAGE_CHARS = 2000
logger = logging.getLogger(__name__)
# Each failed or faulted plugin is logged once per process, not on every catalog request.
_LOGGED_FAILURES: set[str] = set()
_LOGGED_FAILURES_LOCK = threading.Lock()


def _log_once(key: str, message: str, *args: object) -> None:
    with _LOGGED_FAILURES_LOCK:
        if key in _LOGGED_FAILURES:
            return
        _LOGGED_FAILURES.add(key)
    logger.warning(message, *args)


class SourceDescriptor(BaseModel):
    """Public identity, version, and discovery metadata for one source adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter_id: str
    platform: str
    product: str
    origin: str
    adapter_version: str
    parser_version: str
    registry_version: str
    rules_version: str
    supported_extensions: tuple[str, ...] = ()
    stream_probe: bool = False
    capacity_estimation: bool = False
    code_generation: bool = False
    fabric_design: bool = False
    technical_details: bool = False


class TargetDescriptor(TargetPlatformInfo):
    """Validated target metadata together with where the provider came from."""

    origin: str = "builtin"


class PricingDescriptor(PricingProviderInfo):
    """Validated pricing provider metadata together with its origin."""

    origin: str = "builtin"


class PluginCatalog(BaseModel):
    """Everything an operator needs to see which plugins are active and which are not."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    allowlist: tuple[str, ...] | None = None
    sources: tuple[SourceDescriptor, ...]
    targets: tuple[TargetDescriptor, ...]
    pricing: tuple[PricingDescriptor, ...] = ()
    plugins: tuple[PluginLoadResult, ...]
    diagnostics: tuple[Diagnostic, ...]
    failed_count: int


class PluginHost:
    """Single access point for the installed source, target, and pricing plugins."""

    def __init__(
        self,
        sources: SourceAdapterRegistry | None = None,
        targets: TargetPlatformRegistry | None = None,
        *,
        pricing: PricingProviderRegistry | None = None,
        allowlist: Collection[str] | None = None,
    ) -> None:
        self._sources = SourceAdapterRegistry() if sources is None else sources
        self._targets = TargetPlatformRegistry() if targets is None else targets
        self._pricing = PricingProviderRegistry() if pricing is None else pricing
        self._allowlist = tuple(sorted(allowlist)) if allowlist is not None else None

    def sources(self) -> tuple[SourceDescriptor, ...]:
        """Describe every registered source adapter in stable identity order."""
        return tuple(
            SourceDescriptor(
                adapter_id=adapter.adapter_id,
                platform=str(adapter.platform),
                product=adapter.product,
                origin=self._sources.origin_of(adapter.adapter_id),
                adapter_version=adapter.adapter_version,
                parser_version=adapter.parser_version,
                registry_version=adapter.registry_version,
                rules_version=adapter.rules_version,
                supported_extensions=(
                    tuple(adapter.supported_extensions)
                    if isinstance(adapter, SourceFileDiscoveryAdapter)
                    else ()
                ),
                stream_probe=isinstance(adapter, SourceStreamProbeAdapter),
                capacity_estimation=isinstance(adapter, SourceCapacityAdapter),
                code_generation=(
                    isinstance(adapter.platform, SourcePlatform)
                    or (
                        isinstance(adapter, SourceCodeGenerationAdapter)
                        and adapter.supports_code_generation()
                    )
                ),
                fabric_design=isinstance(adapter, SourceFabricDesignAdapter),
                technical_details=(
                    isinstance(adapter.platform, SourcePlatform)
                    or (
                        isinstance(adapter, SourceTechnicalDetailsAdapter)
                        and adapter.supports_technical_details()
                    )
                ),
            )
            for adapter in self._sources.adapters
        )

    def target_catalog(self) -> TargetCatalog:
        """Validated provider metadata plus the providers excluded for inconsistent metadata."""
        return self._targets.catalog()

    def targets(self) -> tuple[TargetDescriptor, ...]:
        """Describe every valid target provider in stable platform order."""
        return tuple(
            TargetDescriptor(
                **info.model_dump(), origin=self._targets.origin_of(info.platform_id)
            )
            for info in self.target_catalog().targets
        )

    def pricing(self) -> tuple[PricingDescriptor, ...]:
        """Describe every healthy pricing provider in stable provider order.

        A provider whose ``info()`` faults is skipped and reported in ``diagnostics``.
        """
        descriptors: list[PricingDescriptor] = []
        for provider in self._pricing.providers:
            info = self._pricing.info_of(provider)
            if info is None:
                continue
            descriptors.append(
                PricingDescriptor(
                    **info.model_dump(), origin=self._pricing.origin_of(info.provider_id)
                )
            )
        return tuple(descriptors)

    def manifests(self) -> tuple[ExtensionManifest, ...]:
        """Manifests of every registered source adapter, target provider, and pricing provider."""
        return (*self._sources.manifests, *self._targets.manifests, *self._pricing.manifests)

    def plugin_results(self) -> tuple[PluginLoadResult, ...]:
        """Per-entry-point outcomes from all plugin registries."""
        return (
            *self._sources.plugin_results,
            *self._targets.plugin_results,
            *self._pricing.plugin_results,
        )

    def diagnostics(self) -> tuple[Diagnostic, ...]:
        """Structured findings for failed plugins, skipped plugins, and invalid providers."""
        findings: list[Diagnostic] = []
        for result in self.plugin_results():
            subject = f"{result.group}/{result.name}"
            if result.status == "failed":
                _log_once(
                    f"plugin:{subject}",
                    "Plugin %s failed to load: %s",
                    subject,
                    (result.detail or "failed to load")[:_MAX_MESSAGE_CHARS],
                )
                findings.append(
                    Diagnostic(
                        code="PLUGIN_LOAD_FAILED",
                        severity="error",
                        stage="plugin",
                        message=f"{subject}: {result.detail or 'failed to load'}"[
                            :_MAX_MESSAGE_CHARS
                        ],
                        remediation=(
                            "Fix or uninstall the plugin distribution, or remove it from the "
                            "plugin allowlist."
                        ),
                    )
                )
            elif result.status == "skipped":
                findings.append(
                    Diagnostic(
                        code="PLUGIN_SKIPPED",
                        severity="info",
                        stage="plugin",
                        message=f"{subject} was not loaded: {result.detail}"[:_MAX_MESSAGE_CHARS],
                    )
                )
            findings.extend(
                Diagnostic(
                    code="PLUGIN_COMPATIBILITY_WARNING",
                    severity="warning",
                    stage="plugin",
                    message=f"{subject}: {warning}"[:_MAX_MESSAGE_CHARS],
                    remediation=(
                        "Ask the plugin author to declare spi_version; server mode rejects "
                        "non-built-in plugins without it."
                    ),
                )
                for warning in result.warnings
            )
        findings.extend(
            Diagnostic(
                code="TARGET_PROVIDER_INVALID",
                severity="error",
                stage="plugin",
                message=f"{fault.platform_id}: {fault.detail}"[:_MAX_MESSAGE_CHARS],
                remediation="Make the provider's info() match its declared properties.",
            )
            for fault in self.target_catalog().faults
        )
        for pricing_fault in self._pricing.faults:
            _log_once(
                f"pricing:{pricing_fault.provider_id}:{pricing_fault.stage}",
                "Pricing provider %s faulted during %s: %s",
                pricing_fault.provider_id,
                pricing_fault.stage,
                pricing_fault.detail[:_MAX_MESSAGE_CHARS],
            )
            findings.append(
                Diagnostic(
                    code="PRICING_PROVIDER_FAULT",
                    severity="error",
                    stage="plugin",
                    message=(
                        f"{pricing_fault.provider_id} faulted during {pricing_fault.stage}: "
                        f"{pricing_fault.detail}"
                    )[:_MAX_MESSAGE_CHARS],
                    remediation=(
                        "Fix or uninstall the pricing plugin; it is skipped and pricing falls "
                        "back to the next organization provider or Azure Retail list rates."
                    ),
                )
            )
        return tuple(findings)

    def catalog(self) -> PluginCatalog:
        """Return one consistent snapshot of sources, targets, pricing, and findings."""
        results = self.plugin_results()
        pricing = self.pricing()
        return PluginCatalog(
            allowlist=self._allowlist,
            sources=self.sources(),
            targets=self.targets(),
            pricing=pricing,
            plugins=results,
            diagnostics=self.diagnostics(),
            failed_count=sum(result.status == "failed" for result in results),
        )
