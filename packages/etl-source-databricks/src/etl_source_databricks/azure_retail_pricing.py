"""Built-in public Azure Retail list pricing catalog for Azure Databricks and Microsoft Fabric.

VM list rates live in dated snapshots ``data/azure-retail-<region>-<YYYY-MM-DD>.json``
(public Azure Retail Prices API list rates, USD, 0% discount); the newest snapshot for
the region is loaded. ``scripts/refresh-azure-retail-pricing.py`` writes new snapshots.
Organization-specific commercial discounts (for example from an optional
``etl_migration.pricing`` plugin) are applied dynamically at sizing time.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from importlib.resources import files
from types import MappingProxyType
from typing import Any

from pydantic import JsonValue

from etl_migration_core.contracts.spi import PricingDiscountProfile
from etl_migration_core.pricing import AZURE_RETAIL_PRICING_PROFILE

HOURS_PER_MONTH = 730.0
HOURS_PER_YEAR = 8760.0
HOURS_PER_THREE_YEARS = 26280.0
PRICING_MAX_AGE_DAYS = 30
DEFAULT_PRICING_REGION = "westeurope"
SNAPSHOT_SCHEMA_VERSION = 1
VM_RATE_COLUMNS = ("vcores", "payg_list_hour", "one_year_list_term", "three_year_list_term")
SNAPSHOT_NAME_RE = re.compile(
    r"^azure-retail-(?P<region>[a-z0-9]+)-(?P<date>\d{4}-\d{2}-\d{2})\.json$"
)
_EXCEL_EPOCH = date(1899, 12, 30)

Number = int | float


@dataclass(frozen=True, slots=True)
class VmListRate:
    """Public list rates for one Azure VM SKU; ``None`` RI terms are not offered."""

    vcores: Number | None
    payg_list_hour: Number | None
    one_year_list_term: Number | None
    three_year_list_term: Number | None

    @property
    def ri_unavailable(self) -> bool:
        return self.one_year_list_term is None or self.three_year_list_term is None


@dataclass(frozen=True, slots=True)
class AzureRetailPriceSnapshot:
    """Validated, read-only dated Azure Retail VM price snapshot."""

    source: str
    region: str
    currency: str
    captured_at: date
    vm_rates: Mapping[str, VmListRate]

    @property
    def pricing_snapshot_serial(self) -> int:
        """Excel serial date of ``captured_at`` (the legacy ``pricing_snapshot_serial``)."""
        return (self.captured_at - _EXCEL_EPOCH).days


@dataclass(frozen=True, slots=True)
class PricingFreshness:
    """Age of a dated pricing snapshot relative to an injected clock."""

    captured_at: date
    age_days: int
    max_age_days: int
    warning: str | None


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


def available_snapshots(region: str = DEFAULT_PRICING_REGION) -> tuple[str, ...]:
    """Packaged snapshot resource names for ``region``, oldest first."""
    names = [
        entry.name
        for entry in (files("etl_source_databricks") / "data").iterdir()
        if (match := SNAPSHOT_NAME_RE.match(entry.name)) and match["region"] == region
    ]
    return tuple(sorted(names))


@lru_cache(maxsize=8)
def load_azure_retail_snapshot(resource: str | None = None) -> AzureRetailPriceSnapshot:
    """Load the named snapshot, or the newest packaged West Europe snapshot."""
    if resource is None:
        snapshots = available_snapshots()
        if not snapshots:
            raise FileNotFoundError("No packaged Azure Retail pricing snapshot found")
        resource = snapshots[-1]
    path = files("etl_source_databricks") / "data" / resource
    return parse_azure_retail_snapshot(json.loads(path.read_text(encoding="utf-8")))


def parse_azure_retail_snapshot(raw: Any) -> AzureRetailPriceSnapshot:
    """Validate a decoded snapshot document (also used by the refresh script)."""
    if not isinstance(raw, dict):
        raise ValueError("Azure Retail pricing snapshot must be a JSON object")
    if raw.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported Azure Retail pricing schema_version {raw.get('schema_version')!r}"
        )
    for key in ("source", "region", "currency", "captured_at"):
        if not isinstance(raw.get(key), str) or not str(raw[key]).strip():
            raise ValueError(f"Azure Retail pricing snapshot '{key}' must be a non-empty string")
    if raw.get("vm_rate_columns") != list(VM_RATE_COLUMNS):
        raise ValueError(f"Azure Retail pricing vm_rate_columns must be {list(VM_RATE_COLUMNS)}")
    raw_rates = raw.get("vm_rates")
    if not isinstance(raw_rates, dict) or not raw_rates:
        raise ValueError("Azure Retail pricing snapshot 'vm_rates' must be a non-empty object")
    rates: dict[str, VmListRate] = {}
    for sku, row in raw_rates.items():
        if not isinstance(row, list) or len(row) != len(VM_RATE_COLUMNS):
            raise ValueError(f"VM rate row for {sku!r} must have {len(VM_RATE_COLUMNS)} columns")
        values = tuple(_optional_number(value, sku) for value in row)
        rates[sku] = VmListRate(*values)
    return AzureRetailPriceSnapshot(
        source=raw["source"],
        region=raw["region"],
        currency=raw["currency"],
        captured_at=date.fromisoformat(raw["captured_at"]),
        vm_rates=MappingProxyType(rates),
    )


def _optional_number(value: object, sku: str) -> Number | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise ValueError(f"VM rate for {sku!r} must contain non-negative numbers or null")
    return value


def build_databricks_pricing_catalog(
    profile: PricingDiscountProfile | None = None,
    snapshot: AzureRetailPriceSnapshot | None = None,
) -> dict[str, JsonValue]:
    """Build a Databricks + Fabric pricing catalog from Azure Retail list rates and a profile."""
    active = AZURE_RETAIL_PRICING_PROFILE if profile is None else profile
    prices = load_azure_retail_snapshot() if snapshot is None else snapshot
    dbu_factor = max(0.0, 1.0 - active.dbu_discount)
    payg_factor = max(0.0, 1.0 - active.vm_payg_discount)
    ri_factor = max(0.0, 1.0 - active.vm_ri_discount)
    dbu_selected = active.dbu_list_unit_rate_usd * dbu_factor
    fabric_payg_month = active.fabric_payg_cu_month_usd
    fabric_1y_month = active.fabric_1y_cu_month_usd
    vm_rates: dict[str, JsonValue] = {}
    for sku, rate in prices.vm_rates.items():
        payg_list = rate.payg_list_hour
        y1_list = rate.one_year_list_term
        y3_list = rate.three_year_list_term
        payg_h = float(payg_list) * payg_factor if payg_list is not None else None
        # A missing reservation term falls back to the PAYG hourly rate.
        if y1_list is not None and float(y1_list) > 0:
            y1_h: float | None = (float(y1_list) / HOURS_PER_YEAR) * ri_factor
        else:
            y1_h = payg_h
        if y3_list is not None and float(y3_list) > 0:
            y3_h: float | None = (float(y3_list) / HOURS_PER_THREE_YEARS) * ri_factor
        else:
            y3_h = payg_h
        vm_rates[sku] = {
            "vcores": rate.vcores,
            "payg_list_hour": payg_list,
            # Legacy catalog contract: 0 marks a missing reservation term.
            "one_year_list_term": y1_list if y1_list is not None else 0,
            "three_year_list_term": y3_list if y3_list is not None else 0,
            "payg_hour": payg_h,
            "one_year_hour": y1_h,
            "three_year_hour": y3_h,
            "ri_unavailable": rate.ri_unavailable,
        }
    return {
        "source": active.display_name,
        "provider_id": active.provider_id,
        "region": active.region,
        "pricing_basis": active.pricing_basis,
        "pricing_snapshot_serial": prices.pricing_snapshot_serial,
        "captured_at": prices.captured_at.isoformat(),
        "fabric_payg_list_cu_hour": active.fabric_payg_list_cu_hour_usd,
        "fabric_payg_selected_cu_hour": fabric_payg_month / HOURS_PER_MONTH,
        "fabric_payg_selected_cu_month": fabric_payg_month,
        "fabric_1y_list_cu_term": active.fabric_1y_list_cu_term_usd,
        "fabric_1y_selected_cu_term": fabric_1y_month * 12.0,
        "fabric_1y_selected_cu_month": fabric_1y_month,
        "dbu_list_unit_rate": active.dbu_list_unit_rate_usd,
        "dbu_selected_unit_rate": dbu_selected,
        "dbu_discount": active.dbu_discount,
        "vm_payg_discount": active.vm_payg_discount,
        "vm_ri_discount": active.vm_ri_discount,
        "has_three_year_rates": True,
        "vm_rates": vm_rates,
    }


DEFAULT_AZURE_RETAIL_PRICING: dict[str, JsonValue] = build_databricks_pricing_catalog(
    AZURE_RETAIL_PRICING_PROFILE
)

__all__ = [
    "DEFAULT_AZURE_RETAIL_PRICING",
    "HOURS_PER_MONTH",
    "HOURS_PER_THREE_YEARS",
    "HOURS_PER_YEAR",
    "PRICING_MAX_AGE_DAYS",
    "AzureRetailPriceSnapshot",
    "PricingFreshness",
    "VmListRate",
    "available_snapshots",
    "build_databricks_pricing_catalog",
    "load_azure_retail_snapshot",
    "parse_azure_retail_snapshot",
    "pricing_freshness",
]
