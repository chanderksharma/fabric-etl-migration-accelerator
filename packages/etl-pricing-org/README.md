# etl-pricing-org

Optional organization commercial pricing discount plugin for the Microsoft Fabric ETL Migration Accelerator.

Registers an `etl_migration.pricing` entry point (`org = etl_pricing_org:OrgPricingProvider`) that supplies organization-specific Fabric CU-month PAYG/1-year reserved rates and Databricks DBU/VM discount fractions layered over the built-in public Azure Retail list pricing in `etl-migration-core`.

## Activation

By default, the accelerator uses public Azure Retail list pricing (`0%` organization discount). Organization discounts take effect only when:

1. `etl-pricing-org` is installed (for example via `pip install "fabric-etl-migration-accelerator[org-pricing]"` or `requirements-editable.txt`), and
2. **Organization Pricing Discounts** (`org_pricing_discounts`) is enabled in **Feature Administration** (`/ui/admin/features`), or `ENABLE_ORG_PRICING_DISCOUNTS = True` is set in the Fabric portfolio assessment notebook.

Administrators can customize the active organization rates and discounts persistently in `/ui/admin/features` or via `GET/PUT/DELETE /api/admin/pricing`, and reset them back to the plugin defaults at any time.

## Installation

```bash
pip install etl-pricing-org
```

Requires Python 3.12 or later and `etl-migration-core`.
