"""Shared Service Provider Interface (SPI) contracts and neutral models."""

from __future__ import annotations

import warnings
from collections.abc import Mapping, Sequence
from typing import Any, Literal, Protocol, Self, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from etl_migration_core.contracts.ir import (
    EtlAsset,
    EtlPackage,
    SourceLocation,
    SourcePlatformId,
)

IR_SPI_VERSION = "1.1.0"
"""Host SPI version. 1.1 is additive over 1.0: plugins declaring 1.0.x keep loading."""

TargetCapability = Literal[
    "evaluate",
    "capacity",
    "codegen",
    "validate",
    "dry_run",
    "deploy",
]


class UnsupportedTargetCapabilityError(NotImplementedError):
    """Raised when a target provider or capability is a roadmap placeholder."""

    def __init__(self, platform_id: str, detail: str) -> None:
        super().__init__(detail)
        self.platform_id = platform_id
        self.detail = detail


class TargetPlatformInfo(BaseModel):
    """Public capability metadata for a registered target platform."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform_id: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=128)
    provider_version: str = Field(min_length=1, max_length=64)
    supported_ir_versions: tuple[str, ...] = ("1.0.0",)
    implemented: bool = False
    status: Literal["ready", "placeholder"] = "placeholder"
    capabilities: tuple[TargetCapability, ...] = ()
    target_kinds: tuple[str, ...] = ()
    description: str = ""


class Diagnostic(BaseModel):
    """Structured diagnostic emitted during intake, evaluation, or compilation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=1, max_length=64)
    severity: Literal["info", "warning", "error"] = "warning"
    stage: Literal[
        "plugin",
        "intake",
        "parse",
        "assess",
        "evaluate",
        "compile",
        "validate",
        "package",
        "deploy",
    ] = "compile"
    message: str = Field(min_length=1, max_length=2000)
    source_location: SourceLocation | None = None
    remediation: str | None = Field(default=None, max_length=1000)


class TargetEvaluation(BaseModel):
    """Target-platform fit evaluation decoupled from source assessment records."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform_id: str = Field(min_length=1, max_length=64)
    implemented: bool = True
    recommended_target: str
    target_components: tuple[str, ...] = ()
    recommendation_reason: str
    required_bindings: tuple[str, ...] = ()
    estimated_effort_days: float | None = None
    migration_wave_override: str | None = None
    diagnostics: tuple[str, ...] = ()
    structured_diagnostics: tuple[Diagnostic, ...] = ()


class TargetArtifact(BaseModel):
    """Target-agnostic generated definition or fail-closed scaffold descriptor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workflow: str = Field(min_length=1, max_length=512)
    target_kind: str = Field(min_length=1, max_length=64)
    validation_state: Literal["blocked", "generated_unvalidated", "scaffold"]
    translation_mode: Literal["native", "scaffold"] = "native"
    deployable: bool = False
    artifact_path: str | None = None
    files: dict[str, str] = Field(default_factory=dict)
    diagnostics: tuple[str, ...] = ()
    structured_diagnostics: tuple[Diagnostic, ...] = ()
    required_bindings: tuple[str, ...] = ()
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class TargetGenerationResult(BaseModel):
    """Target-neutral container returned by a TargetCodeGenerator plugin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform_id: str = Field(min_length=1, max_length=64)
    provider_version: str = Field(min_length=1, max_length=64)
    target_kind: str = Field(min_length=1, max_length=64)
    artifacts: tuple[TargetArtifact, ...] = ()


class TargetCapacityRecommendation(BaseModel):
    """Target-neutral sizing tier recommendation (SKU, DBU, warehouse credits, etc.)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario: str = Field(min_length=1, max_length=64)
    required_units: float = Field(ge=0)
    unit_label: str = Field(min_length=1, max_length=64)
    recommended_tier: str = Field(min_length=1, max_length=128)


class ExcludedCapacityRow(BaseModel):
    """One auto-excluded input row with its source location and exclusion reasons."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_row: int | None = Field(default=None, ge=1)
    asset_name: str = Field(default="", max_length=512)
    status: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=1000)
    details: dict[str, float | int | str | None] = Field(default_factory=dict)


class TargetCapacityResult(BaseModel):
    """Target-neutral capacity estimate returned by a TargetCapacityEstimator plugin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform_id: str = Field(min_length=1, max_length=64)
    provider_version: str = Field(min_length=1, max_length=64)
    model_version: str = Field(min_length=1, max_length=64)
    status: str = Field(min_length=1, max_length=64)
    asset_count: int = Field(ge=0)
    modeled_count: int = Field(ge=0)
    excluded_count: int = Field(ge=0)
    summary_metrics: dict[str, float | int | str] = Field(default_factory=dict)
    recommendations: tuple[TargetCapacityRecommendation, ...] = ()
    excluded_rows: tuple[ExcludedCapacityRow, ...] = ()


class SourceDesignStage(BaseModel):
    """One source-plugin planning stage in a target design."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ordinal: int = Field(ge=1)
    label: str = Field(min_length=1, max_length=128)
    technology: str = Field(min_length=1, max_length=128)
    detail: str = Field(min_length=1, max_length=1000)


class SourceFabricDesign(BaseModel):
    """Provisional target design supplied by a source adapter without codegen.

    ``SourceTargetDesign`` is the target-neutral name for the same model; the class keeps
    its original name so persisted payloads and API schemas do not change.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str = Field(min_length=1, max_length=256)
    summary: str = Field(min_length=1, max_length=2000)
    stages: tuple[SourceDesignStage, ...]
    assumptions: tuple[str, ...] = ()
    required_evidence: tuple[str, ...] = ()
    code_generation_supported: bool = False


SourceTargetDesign = SourceFabricDesign


class TargetValidationResult(BaseModel):
    """Target-neutral validation outcome returned by a TargetValidator plugin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform_id: str = Field(min_length=1, max_length=64)
    provider_version: str = Field(min_length=1, max_length=64)
    valid: bool
    diagnostics: tuple[str, ...] = ()
    structured_diagnostics: tuple[Diagnostic, ...] = ()


class TargetDryRunResult(BaseModel):
    """Target-neutral dry-run deployment plan returned by a TargetDryRunPlanner plugin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform_id: str = Field(min_length=1, max_length=64)
    provider_version: str = Field(min_length=1, max_length=64)
    allowed: bool = False
    destination: str
    blockers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    planned_mutations: tuple[str, ...] = ()


class TargetDeploymentSpec(BaseModel):
    """Target-neutral CI/CD dispatch inputs produced by a TargetDeploymentAdapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform_id: str = Field(min_length=1, max_length=64)
    provider_version: str = Field(min_length=1, max_length=64)
    target_kind: str = Field(min_length=1, max_length=64)
    artifact_path: str = Field(min_length=1, max_length=1024)
    inputs: dict[str, str] = Field(default_factory=dict)


class NeutralWorkloadProfile(BaseModel):
    """Target-agnostic static workload counts extracted from source ETL graphs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_platform: SourcePlatformId
    profile_kind: str = Field(pattern=r"^[a-z][a-z0-9._-]{0,63}$")
    counts: dict[str, int]
    total_steps: int = 0
    heavy_steps: int = 0
    script_steps: int = 0
    orchestration_steps: int = 0
    covered_by_linked_mapping: bool = False


@runtime_checkable
class TargetEvaluator(Protocol):
    """Evaluate a canonical asset against a target platform."""

    def evaluate_asset(
        self,
        package: EtlPackage,
        asset: EtlAsset,
        *,
        base_reason: str,
    ) -> TargetEvaluation: ...


@runtime_checkable
class TargetPlatformProvider(Protocol):
    """Pluggable provider bundle for one migration destination platform."""

    @property
    def platform_id(self) -> str: ...

    @property
    def display_name(self) -> str: ...

    @property
    def provider_version(self) -> str: ...

    @property
    def supported_ir_versions(self) -> tuple[str, ...]: ...

    @property
    def implemented(self) -> bool: ...

    @property
    def capabilities(self) -> tuple[TargetCapability, ...]: ...

    @property
    def description(self) -> str: ...

    def info(self) -> TargetPlatformInfo: ...

    def evaluator(self) -> TargetEvaluator | None: ...


@runtime_checkable
class TargetCodeGenerator(Protocol):
    """Optional capability protocol for target-specific code/artifact generation."""

    @property
    def supported_target_kinds(self) -> tuple[str, ...]: ...

    def generate_package(
        self,
        package: EtlPackage,
        *,
        target_kind: str,
        display_path: str | None = None,
    ) -> TargetGenerationResult: ...


@runtime_checkable
class TargetCodeGeneratorProvider(Protocol):
    """Optional provider extension exposing a TargetCodeGenerator."""

    def code_generator(self) -> TargetCodeGenerator | None: ...


@runtime_checkable
class TargetCapacityEstimator(Protocol):
    """Optional capability protocol for target-specific capacity/cost sizing."""

    def estimate_package_capacity(
        self,
        package: EtlPackage,
    ) -> TargetCapacityResult: ...


@runtime_checkable
class TargetCapacityProvider(Protocol):
    """Optional provider extension exposing a TargetCapacityEstimator."""

    def capacity_estimator(self) -> TargetCapacityEstimator | None: ...


@runtime_checkable
class TargetValidator(Protocol):
    """Optional capability protocol for target-specific generated artifact validation."""

    def validate_artifacts(
        self,
        artifacts: Sequence[TargetArtifact],
    ) -> TargetValidationResult: ...


@runtime_checkable
class TargetValidatorProvider(Protocol):
    """Optional provider extension exposing a TargetValidator."""

    def validator(self) -> TargetValidator | None: ...


@runtime_checkable
class TargetDryRunPlanner(Protocol):
    """Optional capability protocol for pure, network-free deployment dry-run planning."""

    def plan_dry_run(
        self,
        artifacts: Sequence[TargetArtifact],
        *,
        approved_destination: str | None,
        requested_destination: str,
    ) -> TargetDryRunResult: ...


@runtime_checkable
class TargetDryRunProvider(Protocol):
    """Optional provider extension exposing a TargetDryRunPlanner."""

    def dry_run_planner(self) -> TargetDryRunPlanner | None: ...


class PricingProviderInfo(BaseModel):
    """Public metadata for a registered pricing/discount provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=128)
    provider_version: str = Field(min_length=1, max_length=64)
    pricing_basis: str = Field(min_length=1, max_length=64)
    region: str = Field(default="westeurope", min_length=1, max_length=64)
    currency: str = Field(default="USD", min_length=1, max_length=16)
    is_org_discount: bool = True
    description: str = ""


class MeterRate(BaseModel):
    """Target-neutral price for one billing meter.

    ``unit_price`` is the price per ``unit`` before ``discount`` (None when the list price
    comes from elsewhere, such as the Azure VM catalog); ``discount`` is the fraction taken
    off that price.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    unit: str = Field(min_length=1, max_length=64)
    unit_price: float | None = Field(default=None, ge=0.0)
    discount: float = Field(default=0.0, ge=0.0, le=1.0)

    @property
    def net_unit_price(self) -> float | None:
        """Return the discounted unit price, or None when no unit price is set."""
        return None if self.unit_price is None else self.unit_price * (1.0 - self.discount)


FABRIC_CAPACITY_PAYG_METER = "fabric.capacity.payg"
FABRIC_CAPACITY_RESERVED_1Y_METER = "fabric.capacity.reserved_1y"
FABRIC_CAPACITY_PAYG_LIST_METER = "fabric.capacity.payg_list"
FABRIC_CAPACITY_RESERVED_1Y_LIST_METER = "fabric.capacity.reserved_1y_list"
DATABRICKS_DBU_METER = "databricks.dbu"
AZURE_VM_PAYG_METER = "azure.vm.payg"
AZURE_VM_RESERVED_METER = "azure.vm.reserved"

LEGACY_METER_UNITS: Mapping[str, str] = {
    FABRIC_CAPACITY_PAYG_METER: "CU-month",
    FABRIC_CAPACITY_RESERVED_1Y_METER: "CU-month",
    FABRIC_CAPACITY_PAYG_LIST_METER: "CU-hour",
    FABRIC_CAPACITY_RESERVED_1Y_LIST_METER: "CU-year",
    DATABRICKS_DBU_METER: "DBU",
    AZURE_VM_PAYG_METER: "VM-hour",
    AZURE_VM_RESERVED_METER: "VM-hour",
}
"""Meters mirrored by the named PricingDiscountProfile fields, with their units."""

LEGACY_PRICING_FIELDS: Mapping[str, tuple[str, Literal["unit_price", "discount"]]] = {
    "fabric_payg_cu_month_usd": (FABRIC_CAPACITY_PAYG_METER, "unit_price"),
    "fabric_1y_cu_month_usd": (FABRIC_CAPACITY_RESERVED_1Y_METER, "unit_price"),
    "fabric_payg_list_cu_hour_usd": (FABRIC_CAPACITY_PAYG_LIST_METER, "unit_price"),
    "fabric_1y_list_cu_term_usd": (FABRIC_CAPACITY_RESERVED_1Y_LIST_METER, "unit_price"),
    "dbu_list_unit_rate_usd": (DATABRICKS_DBU_METER, "unit_price"),
    "dbu_discount": (DATABRICKS_DBU_METER, "discount"),
    "vm_payg_discount": (AZURE_VM_PAYG_METER, "discount"),
    "vm_ri_discount": (AZURE_VM_RESERVED_METER, "discount"),
}
"""Named profile field -> (meter key, MeterRate attribute) it is kept in sync with."""


def _meter_payload(value: object) -> dict[str, Any]:
    if isinstance(value, BaseModel):
        return value.model_dump()
    return dict(value) if isinstance(value, Mapping) else {}


class PricingDiscountProfile(BaseModel):
    """Commercial pricing and discount parameters applied over Azure Retail list rates.

    ``meters`` is the generic, target-neutral view of every rate. The named Fabric,
    Databricks, and VM fields remain first-class and stay in sync with their meters (see
    ``LEGACY_PRICING_FIELDS``): a profile may be built from either form, an explicitly
    supplied named field wins over a conflicting meter, and every other meter key is kept
    as supplied.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=128)
    pricing_basis: str = Field(min_length=1, max_length=64)
    region: str = Field(default="westeurope", min_length=1, max_length=64)
    currency: str = Field(default="USD", min_length=1, max_length=16)
    is_org_discount: bool = False
    fabric_payg_cu_month_usd: float = Field(default=160.60, ge=0.0)
    fabric_1y_cu_month_usd: float = Field(default=95.50, ge=0.0)
    fabric_payg_list_cu_hour_usd: float = Field(default=0.22, ge=0.0)
    fabric_1y_list_cu_term_usd: float = Field(default=1146.0, ge=0.0)
    dbu_list_unit_rate_usd: float = Field(default=0.30, ge=0.0)
    dbu_discount: float = Field(default=0.0, ge=0.0, le=1.0)
    vm_payg_discount: float = Field(default=0.0, ge=0.0, le=1.0)
    vm_ri_discount: float = Field(default=0.0, ge=0.0, le=1.0)
    meters: dict[str, MeterRate] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _synchronize_meters(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        values = dict(data)
        raw_meters = values.get("meters") or {}
        if not isinstance(raw_meters, Mapping):
            return data
        meters = {str(key): _meter_payload(value) for key, value in raw_meters.items()}
        for field_name, (key, attribute) in LEGACY_PRICING_FIELDS.items():
            if field_name in values:
                continue
            supplied = meters.get(key, {}).get(attribute)
            values[field_name] = (
                supplied if supplied is not None else cls.model_fields[field_name].default
            )
        for key, unit in LEGACY_METER_UNITS.items():
            meters[key] = {"unit": unit, "unit_price": None, "discount": 0.0}
        for field_name, (key, attribute) in LEGACY_PRICING_FIELDS.items():
            meters[key][attribute] = values[field_name]
        values["meters"] = meters
        return values

    def model_copy(
        self, *, update: Mapping[str, Any] | None = None, deep: bool = False
    ) -> Self:
        """Copy the profile, re-validating updates so named fields and meters stay in sync.

        An updated named field also updates its meter; an updated meter also updates the
        named fields it mirrors, unless those fields are updated explicitly too.
        """
        if not update:
            return super().model_copy(deep=deep)
        values = self.model_dump()
        changes = dict(update)
        if "meters" in changes:
            updated = set(changes["meters"] or {})
            for field_name, (key, _attribute) in LEGACY_PRICING_FIELDS.items():
                if key in updated and field_name not in changes:
                    values.pop(field_name, None)
        values.update(changes)
        return self.model_validate(values)

    def fabric_sku_monthly_prices(
        self, tiers: Sequence[int]
    ) -> dict[str, tuple[float, float]]:
        """Compute monthly (PAYG, 1-year RI) USD prices for each Fabric F-SKU tier."""
        return {
            f"F{tier}": (
                round(tier * self.fabric_payg_cu_month_usd, 2),
                round(tier * self.fabric_1y_cu_month_usd, 2),
            )
            for tier in tiers
        }


@runtime_checkable
class PricingProvider(Protocol):
    """Pluggable pricing provider supplying Azure Retail or organization discount profiles."""

    @property
    def provider_id(self) -> str: ...

    @property
    def display_name(self) -> str: ...

    @property
    def provider_version(self) -> str: ...

    def info(self) -> PricingProviderInfo: ...

    def pricing_profile(self) -> PricingDiscountProfile: ...



@runtime_checkable
class TargetDeploymentAdapter(Protocol):
    """Optional capability protocol mapping target artifacts to CI/CD dispatch inputs."""

    def build_deployment_spec(
        self,
        *,
        target_kind: str,
        destination: str,
        artifact_path: str,
        conflict_behavior: str,
    ) -> TargetDeploymentSpec: ...


@runtime_checkable
class TargetDeploymentProvider(Protocol):
    """Optional provider extension exposing a TargetDeploymentAdapter."""

    def deployment_adapter(self) -> TargetDeploymentAdapter | None: ...


def _legacy_alteryx_path_evaluator() -> type:
    from pathlib import Path

    @runtime_checkable
    class AlteryxPathTargetEvaluator(Protocol):
        """Structural fallback used only when etl-target-fabric is not installed."""

        def evaluate_alteryx_path(
            self,
            path: Path,
            *,
            unsupported_tools: Sequence[str],
            default_target: str,
            default_components: Sequence[str],
            default_reason: str,
        ) -> TargetEvaluation: ...

    return AlteryxPathTargetEvaluator


def __getattr__(name: str) -> Any:
    """Serve deprecated names that moved out of the target-neutral SPI."""
    if name == "AlteryxPathTargetEvaluator":
        warnings.warn(
            "etl_migration_core.contracts.spi.AlteryxPathTargetEvaluator is Fabric-specific "
            "and moved to etl_target_fabric.protocols; import it from there.",
            DeprecationWarning,
            stacklevel=2,
        )
        try:
            from etl_target_fabric.protocols import AlteryxPathTargetEvaluator
        except ImportError:
            return _legacy_alteryx_path_evaluator()
        return AlteryxPathTargetEvaluator
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
