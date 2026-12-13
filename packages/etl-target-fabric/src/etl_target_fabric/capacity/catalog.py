"""Immutable loader for the packaged Microsoft Fabric F-SKU capacity catalog.

``data/fabric-sku-catalog.json`` is the single source of truth for the F-SKU ladder,
the Spark burst rule (ADR-003), Dataflow Gen2 burst parameters, workflow complexity
weights, and the reference Azure Retail list prices. ``scripts/generate-capacity-catalog.mjs``
derives the app's ``capacity-catalog.generated.json`` from the same file.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from types import MappingProxyType
from typing import Any

CATALOG_RESOURCE = "fabric-sku-catalog.json"
SUPPORTED_SCHEMA_VERSION = 2
PRICING_MAX_AGE_DAYS = 30


@dataclass(frozen=True, slots=True)
class SparkBurstRule:
    """The single Spark burst rule (ADR-003): per-SKU burst vCore ceilings.

    ``burst_vcores_by_tier`` gives the concurrent Spark vCores each F-SKU allows with burst
    at ``base_vcores_per_cu`` vCores per CU. A different ``vcores_per_cu`` scales the table.
    """

    base_vcores_per_cu: int
    burst_vcores_by_tier: Mapping[int, int]

    def burst_tier(self, vcores: float, vcores_per_cu: float | None = None) -> int | None:
        """First F-SKU tier whose (scaled) burst vCores cover ``vcores``; None above the ladder."""
        scale = self._per_cu(vcores_per_cu) / self.base_vcores_per_cu
        for tier, burst_vcores in self.burst_vcores_by_tier.items():
            if burst_vcores * scale >= vcores:
                return tier
        return None

    def burst_base_cu(self, vcores: float, vcores_per_cu: float | None = None) -> float:
        """Convert concurrent Spark vCores into burst-adjusted base CUs.

        Divides by ``vcores_per_cu`` times the burst multiplier of the first tier that covers
        the vCores (the largest tier's multiplier above the ladder). With the default 2 vCores
        per CU this is ``vCores / 10`` up to 20 vCores (F2, 5x) and ``vCores / 6`` above it.
        """
        if vcores <= 0:
            return 0.0
        per_cu = self._per_cu(vcores_per_cu)
        tier = self.burst_tier(vcores, per_cu)
        if tier is None:
            tier = max(self.burst_vcores_by_tier)
        multiplier = self.burst_vcores_by_tier[tier] / (tier * self.base_vcores_per_cu)
        return vcores / (per_cu * multiplier)

    def _per_cu(self, vcores_per_cu: float | None) -> float:
        if vcores_per_cu is None:
            return float(self.base_vcores_per_cu)
        if vcores_per_cu <= 0:
            raise ValueError("vcores_per_cu must be positive")
        return float(vcores_per_cu)


@dataclass(frozen=True, slots=True)
class DataflowParallelFloor:
    """Minimum base CUs once concurrent dataflows exceed the previous bracket."""

    max_concurrent_dataflows: int | None
    floor_cu: float


@dataclass(frozen=True, slots=True)
class FabricReferencePrices:
    """Reference Azure Retail list prices captured with the catalog."""

    source: str
    region: str
    currency: str
    captured_at: date
    payg_cu_month_usd: float
    one_year_ri_cu_month_usd: float
    monthly_usd_by_sku: Mapping[str, tuple[float, float]]


@dataclass(frozen=True, slots=True)
class PricingFreshness:
    """Age of a dated pricing snapshot relative to an injected clock."""

    captured_at: date
    age_days: int
    max_age_days: int
    warning: str | None


@dataclass(frozen=True, slots=True)
class FabricSkuCatalog:
    """Validated, read-only view of ``fabric-sku-catalog.json``."""

    schema_version: int
    catalog_version: str
    sku_tiers: tuple[int, ...]
    priced_sku_tiers: tuple[int, ...]
    capacity_units_by_sku: Mapping[str, int]
    no_demand_label: str
    overflow_label: str
    spark_burst: SparkBurstRule
    dataflow_engine_burst_factor: float
    dataflow_parallel_floors: tuple[DataflowParallelFloor, ...]
    alteryx_weights: Mapping[str, float]
    informatica_weights: Mapping[str, float]
    reference_prices: FabricReferencePrices

    def pricing_freshness(
        self,
        *,
        now: datetime | None = None,
        max_age_days: int = PRICING_MAX_AGE_DAYS,
    ) -> PricingFreshness:
        """Return the reference price age; ``now`` is injectable for deterministic tests."""
        return pricing_freshness(
            self.reference_prices.captured_at, now=now, max_age_days=max_age_days
        )

    def ladder_tier(self, required_cu: float) -> int | None:
        """Smallest F-SKU tier with at least ``required_cu`` CUs; None above the ladder."""
        return next((tier for tier in self.sku_tiers if tier >= required_cu), None)

    def sku_label(self, tier: int | None) -> str:
        """``F<tier>``, or the unified overflow label when demand exceeds the ladder."""
        return f"F{tier}" if tier is not None else self.overflow_label


def pricing_freshness(
    captured_at: date,
    *,
    now: datetime | None = None,
    max_age_days: int = PRICING_MAX_AGE_DAYS,
) -> PricingFreshness:
    """Compute pricing data age in whole days and a warning once it exceeds ``max_age_days``."""
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    age_days = max(0, (today - captured_at).days)
    warning = (
        f"Pricing data captured {captured_at.isoformat()} is {age_days} days old "
        f"(older than {max_age_days} days); refresh it before quoting costs."
        if age_days > max_age_days
        else None
    )
    return PricingFreshness(
        captured_at=captured_at,
        age_days=age_days,
        max_age_days=max_age_days,
        warning=warning,
    )


def catalog_path() -> Path:
    """Filesystem path of the packaged catalog JSON."""
    return Path(str(files("etl_target_fabric.capacity") / "data" / CATALOG_RESOURCE))


@lru_cache(maxsize=1)
def load_fabric_sku_catalog() -> FabricSkuCatalog:
    """Load and validate the packaged catalog once per process."""
    resource = files("etl_target_fabric.capacity") / "data" / CATALOG_RESOURCE
    return parse_fabric_sku_catalog(json.loads(resource.read_text(encoding="utf-8")))


def parse_fabric_sku_catalog(raw: Any) -> FabricSkuCatalog:
    """Validate a decoded catalog document and return an immutable catalog."""
    doc = _object(raw, "catalog")
    if doc.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported Fabric SKU catalog schema_version {doc.get('schema_version')!r}"
        )
    catalog_version = _text(doc.get("catalog_version"), "catalog_version")

    skus = doc.get("skus")
    if not isinstance(skus, list) or not skus:
        raise ValueError("Fabric SKU catalog 'skus' must be a non-empty list")
    tiers: list[int] = []
    priced: list[int] = []
    capacity_units: dict[str, int] = {}
    for index, item in enumerate(skus):
        sku = _object(item, f"skus[{index}]")
        name = _text(sku.get("name"), f"skus[{index}].name")
        units = _positive_int(sku.get("capacity_units"), f"skus[{index}].capacity_units")
        if name != f"F{units}":
            raise ValueError(f"SKU {name!r} does not match its capacity_units {units}")
        if tiers and units <= tiers[-1]:
            raise ValueError("Fabric SKU tiers must be strictly ascending")
        is_priced = sku.get("priced")
        if not isinstance(is_priced, bool):
            raise ValueError(f"skus[{index}].priced must be a boolean")
        if is_priced and len(priced) != len(tiers):
            raise ValueError("Priced SKUs must be a contiguous prefix of the ladder")
        tiers.append(units)
        capacity_units[name] = units
        if is_priced:
            priced.append(units)

    labels = _object(doc.get("labels"), "labels")
    spark = _object(doc.get("spark"), "spark")
    base_vcores_per_cu = _positive_int(spark.get("base_vcores_per_cu"), "spark.base_vcores_per_cu")
    raw_burst = _object(spark.get("burst_vcores_by_sku"), "spark.burst_vcores_by_sku")
    if list(raw_burst) != list(capacity_units):
        raise ValueError("burst_vcores_by_sku must list every SKU in ladder order")
    burst_by_tier = {
        capacity_units[name]: _positive_int(value, f"burst_vcores_by_sku.{name}")
        for name, value in raw_burst.items()
    }
    previous_burst = 0
    for tier, burst_vcores in burst_by_tier.items():
        if burst_vcores <= previous_burst:
            raise ValueError("burst_vcores_by_sku must be strictly ascending")
        if burst_vcores < tier * base_vcores_per_cu:
            raise ValueError(f"burst_vcores_by_sku.F{tier} is below the SKU's base vCores")
        previous_burst = burst_vcores

    dataflow = _object(doc.get("dataflow_gen2"), "dataflow_gen2")
    raw_floors = dataflow.get("parallel_task_floors")
    if not isinstance(raw_floors, list) or not raw_floors:
        raise ValueError("dataflow_gen2.parallel_task_floors must be a non-empty list")
    floors: list[DataflowParallelFloor] = []
    for index, item in enumerate(raw_floors):
        floor = _object(item, f"parallel_task_floors[{index}]")
        bound = floor.get("max_concurrent_dataflows")
        last = index == len(raw_floors) - 1
        if last != (bound is None):
            raise ValueError("Only the last parallel_task_floors bracket may be unbounded")
        floors.append(
            DataflowParallelFloor(
                max_concurrent_dataflows=(
                    None
                    if bound is None
                    else _positive_int(bound, f"parallel_task_floors[{index}]")
                ),
                floor_cu=_non_negative_float(
                    floor.get("floor_cu"), f"parallel_task_floors[{index}].floor_cu"
                ),
            )
        )

    weights = _object(doc.get("complexity_weights"), "complexity_weights")
    prices = _object(doc.get("reference_list_prices"), "reference_list_prices")
    monthly = _object(prices.get("monthly_usd_by_sku"), "monthly_usd_by_sku")
    if list(monthly) != [f"F{tier}" for tier in priced]:
        raise ValueError("monthly_usd_by_sku must list exactly the priced SKUs in order")
    monthly_prices = {
        name: (
            _non_negative_float(_object(row, name).get("payg"), f"{name}.payg"),
            _non_negative_float(_object(row, name).get("one_year_ri"), f"{name}.one_year_ri"),
        )
        for name, row in monthly.items()
    }

    return FabricSkuCatalog(
        schema_version=SUPPORTED_SCHEMA_VERSION,
        catalog_version=catalog_version,
        sku_tiers=tuple(tiers),
        priced_sku_tiers=tuple(priced),
        capacity_units_by_sku=MappingProxyType(capacity_units),
        no_demand_label=_text(labels.get("no_demand"), "labels.no_demand"),
        overflow_label=_text(labels.get("overflow"), "labels.overflow"),
        spark_burst=SparkBurstRule(
            base_vcores_per_cu=base_vcores_per_cu,
            burst_vcores_by_tier=MappingProxyType(burst_by_tier),
        ),
        dataflow_engine_burst_factor=_positive_float(
            dataflow.get("engine_burst_factor"), "dataflow_gen2.engine_burst_factor"
        ),
        dataflow_parallel_floors=tuple(floors),
        alteryx_weights=_weights(weights.get("alteryx"), "alteryx"),
        informatica_weights=_weights(weights.get("informatica"), "informatica"),
        reference_prices=FabricReferencePrices(
            source=_text(prices.get("source"), "reference_list_prices.source"),
            region=_text(prices.get("region"), "reference_list_prices.region"),
            currency=_text(prices.get("currency"), "reference_list_prices.currency"),
            captured_at=date.fromisoformat(
                _text(prices.get("captured_at"), "reference_list_prices.captured_at")
            ),
            payg_cu_month_usd=_non_negative_float(
                prices.get("payg_cu_month_usd"), "payg_cu_month_usd"
            ),
            one_year_ri_cu_month_usd=_non_negative_float(
                prices.get("one_year_ri_cu_month_usd"), "one_year_ri_cu_month_usd"
            ),
            monthly_usd_by_sku=MappingProxyType(monthly_prices),
        ),
    )


def _object(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Fabric SKU catalog {where} must be an object")
    return value


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Fabric SKU catalog {where} must be a non-empty string")
    return value


def _positive_int(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"Fabric SKU catalog {where} must be a positive integer")
    return value


def _non_negative_float(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise ValueError(f"Fabric SKU catalog {where} must be a non-negative number")
    return float(value)


def _positive_float(value: Any, where: str) -> float:
    number = _non_negative_float(value, where)
    if number <= 0:
        raise ValueError(f"Fabric SKU catalog {where} must be positive")
    return number


def _weights(value: Any, where: str) -> Mapping[str, float]:
    raw = _object(value, f"complexity_weights.{where}")
    if not raw:
        raise ValueError(f"Fabric SKU catalog complexity_weights.{where} is empty")
    return MappingProxyType(
        {key: _non_negative_float(weight, f"{where}.{key}") for key, weight in raw.items()}
    )


FABRIC_SKU_CATALOG = load_fabric_sku_catalog()

__all__ = [
    "FABRIC_SKU_CATALOG",
    "PRICING_MAX_AGE_DAYS",
    "DataflowParallelFloor",
    "FabricReferencePrices",
    "FabricSkuCatalog",
    "PricingFreshness",
    "SparkBurstRule",
    "catalog_path",
    "load_fabric_sku_catalog",
    "parse_fabric_sku_catalog",
    "pricing_freshness",
]
