"""Official Azure Databricks VM node-type catalog and exact vCPU resolver.

Sourced from Microsoft Learn and Azure Databricks documentation:
- https://azure.microsoft.com/en-us/pricing/details/databricks/
- https://learn.microsoft.com/en-us/azure/databricks/compute/flexible-node-type-instances
- https://learn.microsoft.com/en-us/azure/databricks/compute/gpu
- https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/overview

Covers all current and legacy Azure Databricks VM families (D, DC, DS, E, EC,
F, FX, H, HB, HC, HX, L, M, NC, NCC, ND, NV), including legacy Dv2/DSv2 SKUs
whose names do not equal their vCPU counts, constrained-vCPU SKUs, and Azure
pricing short display names (e.g. ``D4ads v5`` -> ``Standard_D4ads_v5``).
"""

from __future__ import annotations

import re

# Legacy Dv2/DSv2 VM sizes where the numeric suffix is a tier code, not vCPUs.
_LEGACY_V2_VCORES: dict[str, int] = {
    "Standard_D1_v2": 1,
    "Standard_D2_v2": 2,
    "Standard_D3_v2": 4,
    "Standard_D4_v2": 8,
    "Standard_D5_v2": 16,
    "Standard_D11_v2": 2,
    "Standard_D12_v2": 4,
    "Standard_D13_v2": 8,
    "Standard_D14_v2": 16,
    "Standard_D15_v2": 20,
    "Standard_DS1_v2": 1,
    "Standard_DS2_v2": 2,
    "Standard_DS3_v2": 4,
    "Standard_DS4_v2": 8,
    "Standard_DS5_v2": 16,
    "Standard_DS11_v2": 2,
    "Standard_DS12_v2": 4,
    "Standard_DS13_v2": 8,
    "Standard_DS14_v2": 16,
    "Standard_DS15_v2": 20,
}

# Series specifications: (prefix, suffix, supported vCPU counts).
_SERIES_SPECS: tuple[tuple[str, str, tuple[int, ...]], ...] = (
    # D-series general purpose (v3, v4, v5, v6, v7)
    ("D", "_v3", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "s_v3", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "_v4", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "s_v4", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "d_v4", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "ds_v4", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "a_v4", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "as_v4", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "s_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "d_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "ds_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "as_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "ads_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "ls_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "lds_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "ps_v5", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "pds_v5", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "pls_v5", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "plds_v5", (2, 4, 8, 16, 32, 48, 64)),
    ("D", "s_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128, 192)),
    ("D", "ds_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128, 192)),
    ("D", "as_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "ads_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "ls_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128, 192)),
    ("D", "lds_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128, 192)),
    ("D", "als_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "alds_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "ps_v6", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "pds_v6", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "pls_v6", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "plds_v6", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("D", "ns_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "nds_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "nls_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "nlds_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "s_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128, 192, 248, 372)),
    ("D", "ds_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128, 192, 248, 372)),
    ("D", "ls_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128, 192, 248, 372)),
    ("D", "lds_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128, 192, 248, 372)),
    ("D", "as_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128, 160)),
    ("D", "ads_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128, 160)),
    ("D", "als_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128, 160)),
    ("D", "alds_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128, 160)),
    ("D", "ps_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "pds_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "pls_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("D", "plds_v7", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    # DC-series confidential general purpose
    ("DC", "s_v3", (1, 2, 4, 8, 16, 24, 32, 48)),
    ("DC", "ds_v3", (1, 2, 4, 8, 16, 24, 32, 48)),
    ("DC", "as_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("DC", "ads_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("DC", "as_cc_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("DC", "ads_cc_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("DC", "as_v6", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("DC", "ads_v6", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("DC", "es_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("DC", "eds_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    # E-series memory optimized (v3, v4, v5, v6, v7)
    ("E", "_v3", (2, 4, 8, 16, 20, 32, 48, 64)),
    ("E", "s_v3", (2, 4, 8, 16, 20, 32, 48, 64)),
    ("E", "_v4", (2, 4, 8, 16, 20, 32, 48, 64)),
    ("E", "s_v4", (2, 4, 8, 16, 20, 32, 48, 64)),
    ("E", "d_v4", (2, 4, 8, 16, 20, 32, 48, 64)),
    ("E", "ds_v4", (2, 4, 8, 16, 20, 32, 48, 64)),
    ("E", "is_v4", (80,)),
    ("E", "ids_v4", (80,)),
    ("E", "a_v4", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "as_v4", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "s_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "d_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "ds_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "i_v5", (104,)),
    ("E", "is_v5", (104,)),
    ("E", "id_v5", (104,)),
    ("E", "ids_v5", (104,)),
    ("E", "as_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "ads_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "ias_v5", (112,)),
    ("E", "iads_v5", (112,)),
    ("E", "bs_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("E", "bds_v5", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("E", "ibs_v5", (112,)),
    ("E", "ibds_v5", (112,)),
    ("E", "ps_v5", (2, 4, 8, 16, 20, 32)),
    ("E", "pds_v5", (2, 4, 8, 16, 20, 32)),
    ("E", "s_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128)),
    ("E", "ds_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128)),
    ("E", "is_v6", (192,)),
    ("E", "ids_v6", (192,)),
    ("E", "bs_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("E", "bds_v6", (2, 4, 8, 16, 32, 48, 64, 96, 128)),
    ("E", "ibs_v6", (192,)),
    ("E", "ibds_v6", (192,)),
    ("E", "as_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128)),
    ("E", "ads_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128)),
    ("E", "ps_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "pds_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("E", "ns_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128)),
    ("E", "nds_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128)),
    ("E", "s_v7", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128, 192, 248, 372)),
    ("E", "ds_v7", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128, 192, 248, 372)),
    ("E", "as_v7", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128, 160)),
    ("E", "ads_v7", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128, 160)),
    ("E", "ps_v7", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128)),
    ("E", "pds_v7", (2, 4, 8, 16, 20, 32, 48, 64, 96, 128)),
    # EC-series confidential memory optimized
    ("EC", "as_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("EC", "ads_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("EC", "as_cc_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("EC", "ads_cc_v5", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("EC", "ias_v5", (96,)),
    ("EC", "iads_v5", (96,)),
    ("EC", "as_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    ("EC", "ads_v6", (2, 4, 8, 16, 20, 32, 48, 64, 96)),
    # F-series & FX-series compute optimized
    ("F", "", (1, 2, 4, 8, 16)),
    ("F", "s", (1, 2, 4, 8, 16)),
    ("F", "s_v2", (2, 4, 8, 16, 32, 48, 64, 72)),
    ("FX", "mds", (4, 12, 24, 36, 48)),
    ("FX", "ms_v2", (4, 8, 12, 16, 24, 32, 48, 64, 96)),
    ("FX", "mds_v2", (4, 8, 12, 16, 24, 32, 48, 64, 96)),
    ("F", "als_v6", (2, 4, 8, 16, 32, 48, 64)),
    ("F", "ams_v6", (2, 4, 8, 16, 32, 48, 64)),
    ("F", "as_v6", (2, 4, 8, 16, 32, 48, 64)),
    ("F", "ads_v7", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("F", "as_v7", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("F", "amds_v7", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("F", "ams_v7", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("F", "alds_v7", (2, 4, 8, 16, 32, 48, 64, 96)),
    ("F", "als_v7", (2, 4, 8, 16, 32, 48, 64, 96)),
    # H-series HPC
    ("H", "", (8, 16)),
    ("H", "m", (8, 16)),
    ("H", "r", (16,)),
    ("H", "mr", (16,)),
    ("HB", "rs", (60,)),
    ("HB", "rs_v2", (120,)),
    ("HB", "rs_v3", (120,)),
    ("HB", "rs_v4", (176,)),
    ("HC", "rs", (44,)),
    ("HX", "rs", (176,)),
    # L-series storage optimized (v1, v2, v3, v4, v5)
    ("L", "s", (4, 8, 16, 32)),
    ("L", "s_v2", (8, 16, 32, 48, 64, 80)),
    ("L", "s_v3", (8, 16, 32, 48, 64, 80)),
    ("L", "as_v3", (8, 16, 32, 48, 64, 80)),
    ("L", "aos_v4", (4, 8, 12, 16, 24, 32, 48, 64, 80)),
    ("L", "as_v4", (4, 8, 16, 32, 48, 64, 80)),
    ("L", "s_v4", (4, 8, 16, 32, 48, 64, 80)),
    ("L", "ps_v5", (4, 8, 16, 32, 48, 64, 80, 96)),
    ("L", "aos_v5", (4, 8, 12, 16, 24, 32, 48, 64, 80, 96)),
    ("L", "as_v5", (4, 8, 16, 32, 48, 64, 80, 96)),
    # M-series large memory (v1, v2, v3, v4)
    ("M", "ms", (8, 16, 32, 64, 128)),
    ("M", "ts", (32,)),
    ("M", "ls", (32, 64)),
    ("M", "s", (64, 128)),
    ("M", "m", (64, 128)),
    ("M", "s_v2", (32, 64, 128, 192, 208, 416)),
    ("M", "ds_v2", (32, 64, 128, 192, 208, 416)),
    ("M", "ms_v2", (32, 64, 128, 192, 208, 416)),
    ("M", "dms_v2", (32, 64, 128, 192, 208, 416)),
    ("M", "s_v3", (16, 32, 64, 128, 176, 416, 624, 832)),
    ("M", "ds_v3", (16, 32, 64, 128, 176, 416, 624, 832)),
    ("M", "ms_v3", (16, 32, 64, 128, 176, 416, 624, 832)),
    ("M", "dms_v3", (16, 32, 64, 128, 176, 416, 624, 832)),
    ("M", "bs_v3", (16, 32, 64, 128, 176)),
    ("M", "bds_v3", (16, 32, 64, 128, 176)),
    ("M", "ps_v4", (16, 32, 64, 128)),
    ("M", "pds_v4", (16, 32, 64, 128)),
    # GPU series (NC, NCC, ND, NV)
    ("NC", "", (6, 12, 24)),
    ("NC", "r", (24,)),
    ("NC", "s_v2", (6, 12, 24)),
    ("NC", "rs_v2", (24,)),
    ("NC", "s_v3", (6, 12, 24)),
    ("NC", "rs_v3", (24,)),
    ("NC", "as_T4_v3", (4, 8, 16, 64)),
    ("NC", "ads_A100_v4", (24, 48, 96)),
    ("NC", "ads_H100_v5", (40,)),
    ("NC", "adis_H100_v5", (80,)),
    ("NCC", "ads_H100_v5", (40,)),
    ("NC", "ads_RTXPRO6000BSE_v6", (48, 96)),
    ("ND", "s", (6, 12, 24)),
    ("ND", "rs", (24,)),
    ("ND", "rs_v2", (40,)),
    ("ND", "asr_v4", (96,)),
    ("ND", "asr_A100_v4", (96,)),
    ("ND", "amsr_A100_v4", (96,)),
    ("ND", "isr_H100_v5", (96,)),
    ("ND", "isr_H200_v5", (96,)),
    ("ND", "isr_MI300X_v5", (96,)),
    ("ND", "isr_GB200_v6", (128,)),
    ("ND", "isr_GB300_v6", (128,)),
    ("NV", "", (6, 12, 24)),
    ("NV", "s_v3", (12, 24, 48)),
    ("NV", "as_v4", (4, 8, 16, 32)),
    ("NV", "ads_A10_v5", (6, 12, 18, 36, 72)),
    ("NV", "adms_A10_v5", (36,)),
    ("NV", "ads_V710_v5", (4, 8, 12, 24)),
    ("NV", "adms_V710_v5", (28,)),
)

_CONSTRAINED_SKU_RE = re.compile(
    r"^(Standard_[A-Za-z]+?)([1-9][0-9]{0,3})-([1-9][0-9]{0,3})([A-Za-z0-9_]*)$",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")


def _build_catalog() -> dict[str, int]:
    catalog: dict[str, int] = {
        sku.casefold(): vcpus for sku, vcpus in _LEGACY_V2_VCORES.items()
    }
    for prefix, suffix, sizes in _SERIES_SPECS:
        for size in sizes:
            sku = f"Standard_{prefix}{size}{suffix}"
            catalog[sku.casefold()] = size
    return catalog


DATABRICKS_VM_VCORES: dict[str, int] = _build_catalog()


def normalize_vm_sku_key(sku: str) -> str:
    """Normalize ARM or Azure Pricing display VM names to a canonical casefolded key.

    Examples:
    - ``"Standard_D4ads_v5"`` -> ``"standard_d4ads_v5"``
    - ``"D4ads v5"`` -> ``"standard_d4ads_v5"``
    - ``"Standard D4ads v5"`` -> ``"standard_d4ads_v5"``
    - ``"NC24ads A100 v4"`` -> ``"standard_nc24ads_a100_v4"``
    """
    cleaned = sku.strip()
    if not cleaned:
        return ""
    underscored = _WHITESPACE_RE.sub("_", cleaned)
    lowered = underscored.casefold()
    if lowered.startswith("standard_"):
        return lowered
    return f"standard_{lowered}"


def lookup_databricks_vm_vcores(sku: str) -> int | None:
    """Resolve an official Azure Databricks VM SKU to its exact vCPU count.

    Accepts standard ARM names (case-insensitive), Azure Pricing display names
    (e.g. ``D4ads v5``), and constrained-vCPU SKUs (e.g. ``Standard_E16-8ds_v5``
    -> 8 active vCPUs when ``Standard_E16ds_v5`` is in the catalog). Returns
    ``None`` for unknown or malformed VM names.
    """
    key = normalize_vm_sku_key(sku)
    if not key:
        return None
    direct = DATABRICKS_VM_VCORES.get(key)
    if direct is not None:
        return direct
    match = _CONSTRAINED_SKU_RE.fullmatch(key)
    if match is None:
        return None
    prefix, base_token, constrained_token, suffix = match.groups()
    base_sku = f"{prefix}{base_token}{suffix}".casefold()
    base_vcpus = DATABRICKS_VM_VCORES.get(base_sku)
    if base_vcpus is None:
        return None
    constrained = int(constrained_token)
    if 1 <= constrained < base_vcpus:
        return constrained
    return None
