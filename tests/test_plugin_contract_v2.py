"""Plugin contract v2: SPI compatibility, one loader, trust policy, neutral core, conformance."""

from __future__ import annotations

import subprocess
import sys
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pytest

import etl_migration_core.intake.archive as legacy_archive
from etl_migration_core import io as core_io
from etl_migration_core.contracts.compat import is_spi_compatible
from etl_migration_core.contracts.spi import (
    AZURE_VM_RESERVED_METER,
    DATABRICKS_DBU_METER,
    FABRIC_CAPACITY_PAYG_METER,
    IR_SPI_VERSION,
    MeterRate,
    PricingDiscountProfile,
    SourceFabricDesign,
    SourceTargetDesign,
)
from etl_migration_core.contracts.testing import (
    assert_pricing_provider_conforms,
    assert_source_adapter_conforms,
    assert_target_provider_conforms,
)
from etl_migration_core.host import PluginHost
from etl_migration_core.intake.domain import DiscoveryLimits
from etl_migration_core.plugins import (
    PluginTrustError,
    RegistryFrozenError,
    distribution_fingerprints,
    plugin_allowlist_from_environment,
    require_compatible_spi,
)
from etl_migration_core.pricing import AzureRetailPricingProvider, create_default_pricing_registry
from etl_migration_core.sources.alteryx import AlteryxSourceAdapter
from etl_migration_core.sources.defaults import create_default_registry
from etl_migration_core.sources.informatica_idmc import IdmcSourceAdapter
from etl_migration_core.sources.informatica_powercenter import PowerCenterSourceAdapter
from etl_migration_core.sources.registry import SourceAdapterRegistry
from etl_migration_core.targets import builtin_placeholder_providers, create_target_registry
from etl_pricing_org import OrgPricingProvider
from etl_source_databricks import DatabricksWorkbookAdapter
from etl_target_fabric.provider import FabricTargetEvaluator, FabricTargetProvider

ROOT = Path(__file__).parents[1]
ALTERYX_SAMPLE = ROOT / "alteryx-workflows" / "02_low_west_sample.yxmd"
SSIS_FIXTURE = ROOT / "examples/plugins/synthetic-ssis/fixtures/synthetic-package.dtsx"
SOURCES = "etl_migration_core.sources.registry.entry_points"


def _example(name: str, package: str) -> ModuleType:
    source = ROOT / "examples" / "plugins" / name / "src" / package / "__init__.py"
    spec = spec_from_file_location(f"{package}_contract_v2", source)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass(frozen=True)
class _Dist:
    name: str
    version: str = "1.0.0"


class _EntryPoint:
    def __init__(self, name: str, factory: object, dist: object = None) -> None:
        self.name = name
        self.dist = dist
        self._factory = factory

    def load(self) -> object:
        return self._factory


def _adapter(spi_version: str | None = None, adapter_id: str = "contract-ssis") -> object:
    module = _example("synthetic-ssis", "etl_source_ssis_example")
    adapter = module.SyntheticSsisAdapter()
    adapter.adapter_id = adapter_id
    if spi_version is None:
        type(adapter).spi_version = None
    else:
        adapter.spi_version = spi_version
    return adapter


def _patch_sources(monkeypatch: pytest.MonkeyPatch, *entries: _EntryPoint) -> None:
    monkeypatch.setattr(SOURCES, lambda **_kwargs: list(entries))


@pytest.mark.parametrize(
    ("version", "compatible"),
    [
        ("1.0.0", True),
        ("1.0", True),
        ("1.1.7", True),
        (IR_SPI_VERSION, True),
        ("1.2.0", False),
        ("2.0.0", False),
        ("0.9.0", False),
        ("latest", False),
        (110, False),
    ],
)
def test_spi_compatibility_is_same_major_and_not_newer_minor(
    version: object, compatible: bool
) -> None:
    assert IR_SPI_VERSION == "1.1.0"
    assert is_spi_compatible(version) is compatible

    class Component:
        spi_version = version

    if compatible:
        require_compatible_spi(Component(), "component")
    else:
        with pytest.raises(ValueError, match=r"is incompatible with 1\.1\.0"):
            require_compatible_spi(Component(), "component")


def test_undeclared_spi_version_loads_with_a_warning_outside_server_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_sources(monkeypatch, _EntryPoint("legacy", _adapter(None), _Dist("acme-ssis")))
    registry = SourceAdapterRegistry()

    assert registry.load_entry_points(on_error="raise", mode="desktop") == 1
    (result,) = registry.plugin_results
    assert result.status == "loaded"
    assert result.manifest is not None and result.manifest.spi_version is None
    assert "does not declare spi_version" in result.warnings[0]
    diagnostics = PluginHost(registry).diagnostics()
    assert [(item.code, item.severity) for item in diagnostics] == [
        ("PLUGIN_COMPATIBILITY_WARNING", "warning")
    ]


def test_server_mode_denies_third_party_plugins_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_party = _adapter("1.0.0", adapter_id="first-party")
    _patch_sources(
        monkeypatch,
        _EntryPoint("acme", _adapter("1.0.0"), _Dist("acme-ssis")),
        _EntryPoint("builtin", first_party, _Dist("etl_source_databricks")),
    )
    monkeypatch.setenv("ACCELERATOR_MODE", "server")
    monkeypatch.delenv("ACCELERATOR_PLUGIN_ALLOWLIST", raising=False)

    registry = create_default_registry(plugin_errors="raise")

    outcomes = {result.name: result for result in registry.plugin_results}
    assert outcomes["acme"].status == "skipped"
    assert "server mode" in (outcomes["acme"].detail or "")
    assert outcomes["builtin"].status == "loaded"
    assert registry.get("contract-ssis") is None


def test_server_mode_rejects_allowlisted_plugin_without_spi_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_sources(
        monkeypatch,
        _EntryPoint("legacy", _adapter(None), _Dist("acme-legacy")),
        _EntryPoint("modern", _adapter("1.1.0", adapter_id="modern"), _Dist("acme-modern")),
    )
    registry = SourceAdapterRegistry()

    loaded = registry.load_entry_points(
        allowlist={"acme-legacy", "modern"}, on_error="record", mode="server"
    )

    assert loaded == 1
    outcomes = {result.name: result for result in registry.plugin_results}
    assert outcomes["legacy"].status == "failed"
    assert "PluginTrustError" in (outcomes["legacy"].detail or "")
    assert outcomes["modern"].status == "loaded"
    with pytest.raises(PluginTrustError, match="server mode requires it"):
        SourceAdapterRegistry().load_entry_points(allowlist={"legacy"}, mode="server")


def test_allowlist_v2_matches_distribution_names_and_enforces_version_pins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_sources(
        monkeypatch,
        _EntryPoint("pinned", _adapter("1.0.0", adapter_id="pinned"), _Dist("Acme_SSIS", "2.1")),
        _EntryPoint("drifted", _adapter("1.0.0", adapter_id="drifted"), _Dist("acme-x", "3.0")),
        _EntryPoint("other", _adapter("1.0.0", adapter_id="other"), _Dist("acme-other")),
    )
    registry = SourceAdapterRegistry()

    loaded = registry.load_entry_points(
        allowlist={"acme-ssis==2.1", "acme-x==2.9"}, on_error="record", mode="local"
    )

    assert loaded == 1
    statuses = {result.name: result.status for result in registry.plugin_results}
    assert statuses == {"pinned": "loaded", "drifted": "failed", "other": "skipped"}
    drifted = next(r for r in registry.plugin_results if r.name == "drifted")
    assert "does not match the pinned version" in (drifted.detail or "")


def test_allowlist_sha256_pin_verifies_the_installed_distribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = metadata.distribution("etl-pricing-org")
    fingerprints = distribution_fingerprints(installed)
    assert fingerprints
    pin = sorted(fingerprints)[0]
    _patch_sources(monkeypatch, _EntryPoint("org-ssis", _adapter("1.0.0"), installed))

    trusted = SourceAdapterRegistry()
    assert trusted.load_entry_points(allowlist={f"org-ssis@sha256:{pin}"}, mode="server") == 1

    tampered = SourceAdapterRegistry()
    assert (
        tampered.load_entry_points(
            allowlist={f"org-ssis@sha256:{'0' * 64}"}, on_error="record", mode="local"
        )
        == 0
    )
    assert "sha256" in (tampered.plugin_results[0].detail or "")


def test_malformed_allowlist_tokens_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACCELERATOR_PLUGIN_ALLOWLIST", "good, bad name")
    with pytest.raises(ValueError, match="ACCELERATOR_PLUGIN_ALLOWLIST"):
        plugin_allowlist_from_environment()
    monkeypatch.setenv(
        "ACCELERATOR_PLUGIN_ALLOWLIST", f" legacy , dist-name==1.0 , x@sha256:{'a' * 64} "
    )
    assert plugin_allowlist_from_environment() == frozenset(
        {"legacy", "dist-name==1.0", f"x@sha256:{'a' * 64}"}
    )


def test_loader_checks_protocol_methods_are_callable(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _adapter("1.0.0")
    adapter.parse = "not callable"  # type: ignore[attr-defined]
    _patch_sources(monkeypatch, _EntryPoint("broken", adapter))
    registry = SourceAdapterRegistry()

    assert registry.load_entry_points(on_error="record") == 0
    assert "must implement parse()" in (registry.plugin_results[0].detail or "")


def test_default_registries_are_frozen_after_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACCELERATOR_PLUGIN_ALLOWLIST", raising=False)
    sources = create_default_registry()
    targets = create_target_registry()
    pricing = create_default_pricing_registry()
    assert sources.frozen and targets.frozen and pricing.frozen

    with pytest.raises(RegistryFrozenError):
        sources.register(_adapter("1.0.0"))  # type: ignore[arg-type]
    with pytest.raises(RegistryFrozenError):
        targets.register(FabricTargetProvider())
    with pytest.raises(RegistryFrozenError):
        pricing.load_entry_points()
    assert sources.extended([_adapter("1.0.0")]).frozen  # type: ignore[list-item]
    assert not create_default_registry(load_entry_points=False).frozen


def test_manifests_describe_builtins_and_entry_point_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_sources(monkeypatch, _EntryPoint("acme", _adapter("1.0.0"), _Dist("acme-ssis", "4.2")))
    registry = create_default_registry(plugin_allowlist={"acme"})

    manifests = {manifest.id: manifest for manifest in registry.manifests}
    assert manifests["contract-ssis"].distribution == "acme-ssis"
    assert manifests["contract-ssis"].distribution_version == "4.2"
    assert manifests["contract-ssis"].spi_version == "1.0.0"
    assert {"file_discovery", "stream_probe"} <= set(manifests["contract-ssis"].capabilities)
    assert manifests["alteryx"].distribution is None
    host = PluginHost(registry, create_target_registry(load_entry_points=False))
    assert {(item.kind, item.id) for item in host.manifests()} >= {
        ("source", "alteryx"),
        ("target", "databricks"),
    }


def test_pricing_meters_and_named_rates_are_interchangeable() -> None:
    legacy = PricingDiscountProfile(
        provider_id="acme",
        display_name="Acme",
        pricing_basis="net",
        fabric_payg_cu_month_usd=100.0,
        dbu_list_unit_rate_usd=0.5,
        dbu_discount=0.2,
        vm_ri_discount=0.1,
    )
    from_meters = PricingDiscountProfile(
        provider_id="acme",
        display_name="Acme",
        pricing_basis="net",
        meters={
            FABRIC_CAPACITY_PAYG_METER: MeterRate(unit="CU-month", unit_price=100.0),
            DATABRICKS_DBU_METER: MeterRate(unit="DBU", unit_price=0.5, discount=0.2),
            AZURE_VM_RESERVED_METER: MeterRate(unit="VM-hour", discount=0.1),
        },
    )
    assert from_meters == legacy
    assert legacy.meters[DATABRICKS_DBU_METER].net_unit_price == pytest.approx(0.4)
    assert legacy.fabric_sku_monthly_prices((2,)) == {"F2": (200.0, 191.0)}

    conflicting = PricingDiscountProfile.model_validate(
        {**legacy.model_dump(), "fabric_payg_cu_month_usd": 90.0}
    )
    assert conflicting.meters[FABRIC_CAPACITY_PAYG_METER].unit_price == 90.0

    edited = legacy.model_copy(update={"dbu_discount": 0.5})
    assert edited.meters[DATABRICKS_DBU_METER].discount == 0.5
    repriced = legacy.model_copy(
        update={"meters": {FABRIC_CAPACITY_PAYG_METER: MeterRate(unit="x", unit_price=80.0)}}
    )
    assert repriced.fabric_payg_cu_month_usd == 80.0
    assert repriced.dbu_discount == 0.2

    extended = legacy.model_copy(
        update={"meters": {"snowflake.credit": MeterRate(unit="credit", unit_price=3.0)}}
    )
    assert extended.meters["snowflake.credit"].unit_price == 3.0
    assert PricingDiscountProfile.model_validate_json(extended.model_dump_json()) == extended


def test_fabric_specific_contracts_moved_out_of_the_neutral_spi() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        from etl_migration_core.contracts.spi import AlteryxPathTargetEvaluator
    assert any(issubclass(item.category, DeprecationWarning) for item in caught)
    from etl_target_fabric.protocols import AlteryxPathTargetEvaluator as moved

    assert AlteryxPathTargetEvaluator is moved
    assert isinstance(FabricTargetEvaluator(), moved)
    assert SourceTargetDesign is SourceFabricDesign
    assert FabricTargetProvider.spi_version == IR_SPI_VERSION


def test_io_layer_sits_below_intake_and_sources() -> None:
    assert legacy_archive.InputRejectedError is core_io.InputRejectedError
    assert legacy_archive.hash_idmc_directory is core_io.hash_directory
    assert DiscoveryLimits is core_io.DiscoveryLimits
    script = (
        "import sys\n"
        "import etl_migration_core.sources.defaults\n"
        "assert 'etl_migration_core.intake' not in sys.modules, 'sources imported intake'\n"
        "from etl_migration_core.intake.discovery import DiscoveryService\n"
        "DiscoveryService()\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr


def test_builtin_source_adapters_conform() -> None:
    fixtures = ROOT / "tests" / "fixtures"
    assert_source_adapter_conforms(
        AlteryxSourceAdapter(), ALTERYX_SAMPLE, unrelated_path=SSIS_FIXTURE
    )
    assert_source_adapter_conforms(
        PowerCenterSourceAdapter(),
        fixtures / "powercenter" / "basic_repository.xml",
        unrelated_path=SSIS_FIXTURE,
    )
    assert_source_adapter_conforms(IdmcSourceAdapter(), fixtures / "idmc" / "basic_export")


def test_databricks_source_plugin_conforms(
    tmp_path: Path, databricks_workbook_factory: Callable[..., Path]
) -> None:
    workbook = databricks_workbook_factory(
        tmp_path / "inventory.xlsx", [{"job_name": "orders", "business_domain": "Sales"}]
    )
    package = assert_source_adapter_conforms(
        DatabricksWorkbookAdapter(), workbook, unrelated_path=SSIS_FIXTURE
    )
    assert package is not None and package.assets[0].native_id == "orders"


def test_example_plugins_conform() -> None:
    ssis = _example("synthetic-ssis", "etl_source_ssis_example").SyntheticSsisAdapter()
    package = assert_source_adapter_conforms(
        ssis, SSIS_FIXTURE, unrelated_path=ALTERYX_SAMPLE, require_spi_version=True
    )
    assert package is not None
    databricks = _example(
        "synthetic-databricks", "etl_target_databricks_example"
    ).SyntheticDatabricksProvider()
    assert_target_provider_conforms(databricks, package, require_spi_version=True)


def test_builtin_target_providers_conform() -> None:
    alteryx = AlteryxSourceAdapter()
    match = alteryx.probe(ALTERYX_SAMPLE, ALTERYX_SAMPLE.name)
    assert match is not None
    package = alteryx.parse(ALTERYX_SAMPLE, match)
    assert_target_provider_conforms(FabricTargetProvider(), package, require_spi_version=True)
    for placeholder in builtin_placeholder_providers():
        assert_target_provider_conforms(placeholder, package)


@pytest.mark.parametrize("provider", [AzureRetailPricingProvider(), OrgPricingProvider()])
def test_pricing_providers_conform(provider: object) -> None:
    profile = assert_pricing_provider_conforms(provider, require_spi_version=True)  # type: ignore[arg-type]
    assert profile.meters[FABRIC_CAPACITY_PAYG_METER].unit_price == (
        profile.fabric_payg_cu_month_usd
    )


def test_conformance_kit_reports_violations() -> None:
    class Unversioned(AzureRetailPricingProvider):
        spi_version = None  # type: ignore[assignment]

    with pytest.raises(AssertionError, match="must declare spi_version"):
        assert_pricing_provider_conforms(Unversioned(), require_spi_version=True)

    class FutureSpi(AzureRetailPricingProvider):
        spi_version = "1.9.0"

    with pytest.raises(AssertionError, match="newer minor"):
        assert_pricing_provider_conforms(FutureSpi())
