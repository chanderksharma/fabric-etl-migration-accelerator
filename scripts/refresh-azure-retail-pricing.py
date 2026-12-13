#!/usr/bin/env python3
"""Opt-in refresh of the packaged Azure Retail VM price snapshot (network required).

Queries the public Azure Retail Prices API for Virtual Machines in one region and writes
a new dated snapshot ``azure-retail-<region>-<YYYY-MM-DD>.json`` next to the current one
in ``packages/etl-source-databricks/src/etl_source_databricks/data``. The sizing code loads
the newest snapshot, so review the diff and run the capacity tests before committing.

This script is a manual maintenance tool: it never runs in tests and refuses to run under
CI (``CI`` environment variable) unless ``--allow-ci`` is passed.

    python scripts/refresh-azure-retail-pricing.py --dry-run
    python scripts/refresh-azure-retail-pricing.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

API_URL = "https://prices.azure.com/api/retail/prices"
API_VERSION = "2023-01-01-preview"
ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "packages/etl-source-databricks/src/etl_source_databricks/data"
COLUMNS = ["vcores", "payg_list_hour", "one_year_list_term", "three_year_list_term"]
_EXCLUDED_SKU_MARKERS = ("spot", "low priority")


def _fetch_page(url: str, timeout: float) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme, parsed.hostname, parsed.path) != (
        "https",
        "prices.azure.com",
        "/api/retail/prices",
    ):
        raise ValueError(f"Refusing to follow a page link outside {API_URL}: {url}")
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("Items"), list):
        raise ValueError("Azure Retail Prices API page is missing the 'Items' list")
    next_link = payload.get("NextPageLink")
    if next_link is not None and not isinstance(next_link, str):
        raise ValueError("Azure Retail Prices API 'NextPageLink' must be a string or null")
    return payload


def fetch_vm_items(region: str, *, timeout: float, max_pages: int) -> list[dict[str, Any]]:
    """Return validated VM price items for ``region``; fails if ``max_pages`` is exceeded."""
    query = urllib.parse.urlencode(
        {
            "api-version": API_VERSION,
            "currencyCode": "'USD'",
            "$filter": f"serviceName eq 'Virtual Machines' and armRegionName eq '{region}'",
        }
    )
    url: str | None = f"{API_URL}?{query}"
    items: list[dict[str, Any]] = []
    pages = 0
    while url:
        pages += 1
        if pages > max_pages:
            raise RuntimeError(f"Pagination cap of {max_pages} pages exceeded; raise --max-pages")
        page = _fetch_page(url, timeout)
        items.extend(_validated_item(item) for item in page["Items"])
        url = page.get("NextPageLink") or None
        print(f"page {pages}: {len(items)} items", file=sys.stderr)
    return items


def _validated_item(item: object) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("Azure Retail price item must be an object")
    for key in ("armSkuName", "type", "skuName", "productName", "unitOfMeasure"):
        if not isinstance(item.get(key), str):
            raise ValueError(f"Azure Retail price item is missing string field {key!r}")
    price = item.get("retailPrice")
    if isinstance(price, bool) or not isinstance(price, int | float) or price < 0:
        raise ValueError(f"Azure Retail price item {item['armSkuName']!r} has invalid retailPrice")
    if item.get("currencyCode", "USD") != "USD":
        raise ValueError("Azure Retail price item is not priced in USD")
    return item


def _clean(value: float) -> int | float:
    rounded = round(float(value), 6)
    return int(rounded) if rounded.is_integer() else rounded


def build_rates(
    items: list[dict[str, Any]], previous: dict[str, list[Any]]
) -> tuple[dict[str, list[Any]], list[str]]:
    """Map API items onto the previous snapshot's SKU universe (Linux PAYG + RI terms)."""
    payg: dict[str, float] = {}
    one_year: dict[str, float] = {}
    three_year: dict[str, float] = {}
    for item in items:
        sku = item["armSkuName"]
        sku_name = item["skuName"].casefold()
        if not sku or any(marker in sku_name for marker in _EXCLUDED_SKU_MARKERS):
            continue
        if "windows" in item["productName"].casefold():
            continue
        price = float(item["retailPrice"])
        if item["type"] == "Consumption" and item["unitOfMeasure"] == "1 Hour":
            payg[sku] = min(price, payg.get(sku, price))
        elif item["type"] == "Reservation":
            term = item.get("reservationTerm")
            if term == "1 Year":
                one_year[sku] = price
            elif term == "3 Years":
                three_year[sku] = price
    rates: dict[str, list[Any]] = {}
    carried_forward: list[str] = []
    for sku, old_row in previous.items():
        if sku not in payg:
            rates[sku] = old_row
            carried_forward.append(sku)
            continue
        rates[sku] = [
            old_row[0],
            _clean(payg[sku]),
            _clean(one_year[sku]) if one_year.get(sku) else None,
            _clean(three_year[sku]) if three_year.get(sku) else None,
        ]
    return rates, carried_forward


def render_snapshot(
    region: str, captured_at: str, rates: dict[str, list[Any]], carried_forward: list[str]
) -> str:
    """Render the snapshot with one VM SKU per line (same layout as the packaged file)."""
    header = {
        "schema_version": 1,
        "source": "Azure Retail Prices API",
        "source_url": API_URL,
        "region": region,
        "currency": "USD",
        "captured_at": captured_at,
        "price_notes": (
            "Public list prices, 0% discount. payg_list_hour is the hourly pay-as-you-go "
            "(Consumption) rate; one_year_list_term and three_year_list_term are the full "
            "Reserved Instance term prices. null means Azure Retail publishes no reservation "
            "for that SKU/term (sizing then falls back to the PAYG hourly rate)."
        ),
        "carried_forward_skus": carried_forward,
        "vm_rate_columns": COLUMNS,
    }
    rows = ",\n".join(f"    {json.dumps(sku)}: {json.dumps(row)}" for sku, row in rates.items())
    return json.dumps(header, indent=2)[:-2] + ',\n  "vm_rates": {\n' + rows + "\n  }\n}\n"


def _latest_snapshot(region: str) -> Path:
    candidates = sorted(DATA_DIR.glob(f"azure-retail-{region}-*.json"))
    if not candidates:
        raise FileNotFoundError(f"No existing {region} snapshot in {DATA_DIR}")
    return candidates[-1]


def _validate(text: str) -> None:
    sys.path.insert(0, str(ROOT / "packages/etl-source-databricks/src"))
    from etl_source_databricks.azure_retail_pricing import parse_azure_retail_snapshot

    parse_azure_retail_snapshot(json.loads(text))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--region", default="westeurope")
    parser.add_argument("--timeout", type=float, default=30.0, help="Per-request timeout (s)")
    parser.add_argument("--max-pages", type=int, default=500, help="Pagination safety cap")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and validate only")
    parser.add_argument("--force", action="store_true", help="Overwrite today's snapshot")
    parser.add_argument("--allow-ci", action="store_true", help="Permit running under CI")
    args = parser.parse_args(argv)
    if os.environ.get("CI") and not args.allow_ci:
        print("Refusing to fetch live prices under CI; pass --allow-ci to override.")
        return 2

    previous_path = _latest_snapshot(args.region)
    previous = json.loads(previous_path.read_text(encoding="utf-8"))["vm_rates"]
    items = fetch_vm_items(args.region, timeout=args.timeout, max_pages=args.max_pages)
    rates, carried_forward = build_rates(items, previous)
    captured_at = datetime.now(UTC).date().isoformat()
    text = render_snapshot(args.region, captured_at, rates, carried_forward)
    _validate(text)
    changed = sum(1 for sku, row in rates.items() if previous.get(sku) != row)
    print(
        f"{len(rates)} SKUs, {changed} changed vs {previous_path.name}, "
        f"{len(carried_forward)} carried forward (not returned by the API)."
    )
    if args.dry_run:
        return 0
    output = DATA_DIR / f"azure-retail-{args.region}-{captured_at}.json"
    if output.exists() and not args.force:
        print(f"{output.name} already exists; pass --force to overwrite.")
        return 1
    output.write_text(text, encoding="utf-8", newline="\n")
    print(f"Wrote {output.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
