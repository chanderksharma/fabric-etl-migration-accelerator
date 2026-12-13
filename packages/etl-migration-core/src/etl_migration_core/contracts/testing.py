"""Public conformance kit for source adapter, target provider, and pricing provider plugins.

Plugin authors call these helpers from their own test suites::

    from etl_migration_core.contracts.testing import assert_source_adapter_conforms

    def test_my_adapter_conforms(tmp_path):
        assert_source_adapter_conforms(MyAdapter(), Path("fixtures/sample.ext"))

Each helper raises ``AssertionError`` with a specific message on the first violation and
exercises the plugin through the same registry the host uses, so registration, SPI
handshake, protocol, and metadata checks match production behavior.
"""

from __future__ import annotations

from pathlib import Path

from etl_migration_core.contracts.compat import spi_incompatibility
from etl_migration_core.contracts.ir import (
    EXTENSIBLE_SOURCE_IR_VERSION,
    IR_VERSION,
    EtlPackage,
    is_ir_compatible,
)
from etl_migration_core.contracts.manifest import ExtensionManifest
from etl_migration_core.contracts.spi import (
    IR_SPI_VERSION,
    LEGACY_PRICING_FIELDS,
    PricingDiscountProfile,
    PricingProvider,
    TargetCapacityProvider,
    TargetCodeGeneratorProvider,
    TargetDeploymentProvider,
    TargetDryRunProvider,
    TargetPlatformProvider,
    TargetValidatorProvider,
    UnsupportedTargetCapabilityError,
)
from etl_migration_core.plugins import ExtensionFaultError
from etl_migration_core.pricing.registry import (
    PricingProviderRegistry,
    pricing_provider_manifest,
)
from etl_migration_core.sources.base import (
    SourceAdapter,
    SourceFileDiscoveryAdapter,
    SourceStreamProbeAdapter,
)
from etl_migration_core.sources.registry import SourceAdapterRegistry, source_adapter_manifest
from etl_migration_core.targets.registry import TargetPlatformRegistry, target_provider_manifest

_SOURCE_METADATA = (
    "adapter_id",
    "product",
    "adapter_version",
    "parser_version",
    "registry_version",
    "rules_version",
)


def _check_spi(component: object, label: str, *, require_spi_version: bool) -> None:
    declared = getattr(component, "spi_version", None)
    if declared is None:
        if require_spi_version:
            raise AssertionError(f"{label} must declare spi_version (host SPI {IR_SPI_VERSION})")
        return
    problem = spi_incompatibility(declared)
    if problem is not None:
        raise AssertionError(
            f"{label} spi_version {declared!r} {problem}; host SPI is {IR_SPI_VERSION}"
        )


def _check_manifest(manifest: ExtensionManifest, expected_id: str, label: str) -> None:
    if manifest.id != expected_id:
        raise AssertionError(f"{label} manifest id {manifest.id!r} != {expected_id!r}")


def assert_source_adapter_conforms(
    adapter: SourceAdapter,
    sample_path: Path | None = None,
    display_path: str | None = None,
    *,
    unrelated_path: Path | None = None,
    require_spi_version: bool = False,
) -> EtlPackage | None:
    """Validate a SourceAdapter: metadata, registration, probing, and deterministic parsing.

    With ``sample_path`` the adapter must detect it (identically through ``probe_bytes``
    when it supports stream probing) and parse it deterministically into JSON round-trip
    stable IR for its own platform; the parsed package is returned. With ``unrelated_path``
    the adapter must decline that file instead of claiming or faulting on it.
    """
    label = f"SourceAdapter {type(adapter).__name__}"
    for field_name in _SOURCE_METADATA:
        value = getattr(adapter, field_name, None)
        if not isinstance(value, str) or not value.strip():
            raise AssertionError(f"SourceAdapter.{field_name} must be a non-empty string")
    _check_spi(adapter, label, require_spi_version=require_spi_version)
    try:
        registry = SourceAdapterRegistry((adapter,))
    except ValueError as error:
        raise AssertionError(f"{label} failed host registration: {error}") from error
    _check_manifest(source_adapter_manifest(adapter), adapter.adapter_id.strip(), label)
    if isinstance(adapter, SourceFileDiscoveryAdapter):
        registry.file_extensions()
    if unrelated_path is not None:
        try:
            unrelated = adapter.probe(unrelated_path, unrelated_path.name)
        except (ValueError, OSError):
            unrelated = None
        except Exception as error:
            raise AssertionError(
                f"{label}.probe must decline unrelated input, not raise {error!r}"
            ) from error
        if unrelated is not None:
            raise AssertionError(f"{label}.probe claimed unrelated input {unrelated_path.name}")
    if sample_path is None:
        return None
    effective_display = display_path or sample_path.name
    detected = registry.detect(sample_path, effective_display)
    if isinstance(adapter, SourceStreamProbeAdapter) and sample_path.is_file():
        stream_detected = registry.detect_bytes(sample_path.read_bytes(), effective_display)
        if stream_detected.match != detected.match:
            raise AssertionError("probe_bytes must match probe for identical file input")
    first = registry.parse(sample_path, detected.match)
    second = registry.parse(sample_path, detected.match)
    if first.model_dump() != second.model_dump():
        raise AssertionError("SourceAdapter.parse must be deterministic across repeated runs")
    if not is_ir_compatible(first.ir_version, (IR_VERSION, EXTENSIBLE_SOURCE_IR_VERSION)):
        raise AssertionError(f"{label} produced unsupported IR version {first.ir_version!r}")
    if EtlPackage.model_validate_json(first.model_dump_json()) != first:
        raise AssertionError(f"{label} produced IR that does not survive a JSON round trip")
    return first


def assert_target_provider_conforms(
    provider: TargetPlatformProvider,
    package: EtlPackage | None = None,
    *,
    require_spi_version: bool = False,
    exercise_capabilities: bool = True,
) -> None:
    """Validate a TargetPlatformProvider: metadata, capability gates, and IR checks.

    Every advertised capability must be backed by its provider protocol. With ``package``
    the evaluator must accept it and reject an unsupported IR major version; with
    ``exercise_capabilities`` codegen (every advertised target kind) and capacity also run
    against it, and may only fail with documented errors, never with a provider fault.
    """
    label = f"TargetPlatformProvider {type(provider).__name__}"
    _check_spi(provider, label, require_spi_version=require_spi_version)
    try:
        registry = TargetPlatformRegistry((provider,))
    except ValueError as error:
        raise AssertionError(f"{label} failed host registration: {error}") from error
    info = registry.get_info(provider.platform_id)
    _check_manifest(
        target_provider_manifest(provider), provider.platform_id.strip().casefold(), label
    )
    if info.implemented and "codegen" in info.capabilities:
        if not isinstance(provider, TargetCodeGeneratorProvider):
            raise AssertionError("codegen capability requires TargetCodeGeneratorProvider")
        generator = provider.code_generator()
        if generator is None or not generator.supported_target_kinds:
            raise AssertionError("codegen provider must expose supported_target_kinds")
    if info.implemented and "capacity" in info.capabilities:
        if not isinstance(provider, TargetCapacityProvider):
            raise AssertionError("capacity capability requires TargetCapacityProvider")
        if provider.capacity_estimator() is None:
            raise AssertionError("capacity provider must return a capacity estimator")
    if (
        info.implemented
        and "validate" in info.capabilities
        and (not isinstance(provider, TargetValidatorProvider) or provider.validator() is None)
    ):
        raise AssertionError("validate capability requires TargetValidatorProvider")
    if (
        info.implemented
        and "dry_run" in info.capabilities
        and (not isinstance(provider, TargetDryRunProvider) or provider.dry_run_planner() is None)
    ):
        raise AssertionError("dry_run capability requires TargetDryRunProvider")
    if (
        info.implemented
        and "deploy" in info.capabilities
        and (
            not isinstance(provider, TargetDeploymentProvider)
            or provider.deployment_adapter() is None
        )
    ):
        raise AssertionError("deploy capability requires TargetDeploymentProvider")
    if package is None or not info.implemented:
        return
    if "evaluate" in info.capabilities and package.assets:
        evaluation = registry.evaluate_asset(
            provider.platform_id, package, package.assets[0], base_reason="Conformance check"
        )
        if evaluation.platform_id.casefold() != provider.platform_id.casefold():
            raise AssertionError("Target evaluator platform_id mismatch")
        future = package.model_copy(update={"ir_version": "99.0.0"})
        try:
            registry.evaluate_asset(
                provider.platform_id, future, future.assets[0], base_reason="Incompatible IR"
            )
        except ValueError:
            pass
        else:
            raise AssertionError("Target provider must reject unsupported IR version '99.0.0'")
    if not exercise_capabilities:
        return
    for target_kind in info.target_kinds if "codegen" in info.capabilities else ():
        try:
            result = registry.generate_package(
                provider.platform_id, package, target_kind=target_kind
            )
        except ExtensionFaultError as error:
            raise AssertionError(f"{label} faulted generating {target_kind}: {error}") from error
        except (ValueError, UnsupportedTargetCapabilityError):
            continue
        if result.target_kind != target_kind:
            raise AssertionError(f"{label} returned {result.target_kind!r} for {target_kind!r}")
    if "capacity" in info.capabilities:
        try:
            registry.estimate_capacity(provider.platform_id, package)
        except ExtensionFaultError as error:
            raise AssertionError(f"{label} faulted estimating capacity: {error}") from error
        except (ValueError, UnsupportedTargetCapabilityError):
            pass


def assert_pricing_provider_conforms(
    provider: PricingProvider,
    *,
    require_spi_version: bool = False,
) -> PricingDiscountProfile:
    """Validate a PricingProvider: registration, stable metadata, and a coherent profile.

    The profile must be deterministic, agree with ``info()`` on identity and discount kind,
    keep its named rates and generic ``meters`` in sync, and survive a JSON round trip.
    Returns the validated profile.
    """
    label = f"PricingProvider {type(provider).__name__}"
    _check_spi(provider, label, require_spi_version=require_spi_version)
    try:
        registry = PricingProviderRegistry((provider,))
    except ValueError as error:
        raise AssertionError(f"{label} failed host registration: {error}") from error
    identity = provider.provider_id.strip()
    _check_manifest(pricing_provider_manifest(provider), identity, label)
    info = registry.info_of(provider)
    profile = registry.profile_of(provider)
    if info is None or profile is None:
        raise AssertionError(f"{label} faulted: {registry.faults}")
    if provider.pricing_profile() != profile or provider.info() != info:
        raise AssertionError(f"{label} must return deterministic info() and pricing_profile()")
    if info.is_org_discount != profile.is_org_discount:
        raise AssertionError(f"{label} info() and pricing_profile() disagree on is_org_discount")
    for field_name, (meter_key, attribute) in LEGACY_PRICING_FIELDS.items():
        meter = profile.meters.get(meter_key)
        if meter is None or getattr(meter, attribute) != getattr(profile, field_name):
            raise AssertionError(f"{label} meter {meter_key!r} disagrees with {field_name}")
    if PricingDiscountProfile.model_validate_json(profile.model_dump_json()) != profile:
        raise AssertionError(f"{label} pricing profile does not survive a JSON round trip")
    profile.fabric_sku_monthly_prices((2, 64))
    return profile


def assert_source_adapter_conformance(
    adapter: SourceAdapter,
    sample_path: Path,
    display_path: str | None = None,
) -> EtlPackage:
    """Backward-compatible name for ``assert_source_adapter_conforms`` with a sample."""
    package = assert_source_adapter_conforms(adapter, sample_path, display_path)
    if package is None:
        raise AssertionError("a sample path must produce a parsed package")
    return package


def assert_target_provider_conformance(
    provider: TargetPlatformProvider,
    package: EtlPackage,
) -> None:
    """Backward-compatible name for ``assert_target_provider_conforms``.

    Keeps the original scope: metadata, capability gates, and IR checks only.
    """
    assert_target_provider_conforms(provider, package, exercise_capabilities=False)


__all__ = [
    "assert_pricing_provider_conforms",
    "assert_source_adapter_conformance",
    "assert_source_adapter_conforms",
    "assert_target_provider_conformance",
    "assert_target_provider_conforms",
]
