"""Fabric F-SKU sizing of concurrent Spark workload demand (ADR-003).

Source plugins that observe Spark telemetry (for example ``etl-source-databricks``)
extract target-neutral workload facts and call :func:`size_spark_workload`; the F-SKU
ladder, the Spark burst rule and the overflow label stay in the Fabric SKU catalog.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from etl_target_fabric.capacity.catalog import FABRIC_SKU_CATALOG, FabricSkuCatalog

SizingBasis = Literal["burst", "base"]


@dataclass(frozen=True, slots=True)
class SparkWorkloadDemand:
    """Target-neutral workload facts for one sizing scenario.

    ``spark_vcores`` are concurrent Spark vCores (any sizing headroom already applied),
    ``non_spark_cu`` concurrent non-Spark base CUs, and ``energy_cu`` the average CU rate
    over the worst 24-hour window, which no burst can cover.
    """

    spark_vcores: float
    vcores_per_cu: float
    non_spark_cu: float = 0.0
    energy_cu: float = 0.0
    basis: SizingBasis = "burst"


@dataclass(frozen=True, slots=True)
class FabricCapacityFit:
    """Required base CUs and the F-SKU that covers them (``tier`` None above the ladder)."""

    concurrency_cu: float
    required_cu: float
    tier: int | None
    sku: str


def spark_base_cu(
    spark_vcores: float,
    vcores_per_cu: float,
    basis: SizingBasis = "burst",
    catalog: FabricSkuCatalog = FABRIC_SKU_CATALOG,
) -> float:
    """Base CUs for concurrent Spark vCores: burst-adjusted, or raw for the ``base`` basis."""
    if basis == "base":
        return max(0.0, spark_vcores) / vcores_per_cu
    return catalog.spark_burst.burst_base_cu(spark_vcores, vcores_per_cu)


def size_spark_workload(
    demand: SparkWorkloadDemand,
    catalog: FabricSkuCatalog = FABRIC_SKU_CATALOG,
) -> FabricCapacityFit:
    """Map Spark plus non-Spark base CUs, floored by the 24-hour energy rate, onto the ladder."""
    concurrency_cu = (
        spark_base_cu(demand.spark_vcores, demand.vcores_per_cu, demand.basis, catalog)
        + demand.non_spark_cu
    )
    required_cu = max(concurrency_cu, demand.energy_cu)
    tier = catalog.ladder_tier(required_cu)
    return FabricCapacityFit(
        concurrency_cu=concurrency_cu,
        required_cu=required_cu,
        tier=tier,
        sku=catalog.sku_label(tier),
    )


__all__ = [
    "FabricCapacityFit",
    "SizingBasis",
    "SparkWorkloadDemand",
    "size_spark_workload",
    "spark_base_cu",
]
