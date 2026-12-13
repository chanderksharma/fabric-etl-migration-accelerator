"""Semantic-version compatibility between plugins and the host Service Provider Interface.

A plugin built against SPI ``M.m`` runs on a host with SPI ``M.n`` whenever ``m <= n``:
minor releases only add optional capabilities, so a plugin never needs more than the host
offers. A different major version is a breaking change and is always rejected. The patch
component and any pre-release or build suffix never affect compatibility.
"""

from __future__ import annotations

import re

from etl_migration_core.contracts.spi import IR_SPI_VERSION

BASELINE_SPI_VERSION = "1.0.0"
"""The SPI a plugin is assumed to target when it does not declare ``spi_version``."""

_SPI_VERSION_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?(?:[-+][0-9A-Za-z.-]+)?$"
)


def parse_spi_version(version: object) -> tuple[int, int, int] | None:
    """Return ``(major, minor, patch)`` for a ``MAJOR.MINOR[.PATCH]`` string, else None."""
    if not isinstance(version, str):
        return None
    match = _SPI_VERSION_PATTERN.fullmatch(version.strip())
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def is_spi_compatible(plugin_version: object, host_version: str = IR_SPI_VERSION) -> bool:
    """Return True when the same major is declared and the plugin minor is not newer."""
    plugin = parse_spi_version(plugin_version)
    host = parse_spi_version(host_version)
    if plugin is None or host is None:
        return False
    return plugin[0] == host[0] and plugin[1] <= host[1]


def spi_incompatibility(plugin_version: object, host_version: str = IR_SPI_VERSION) -> str | None:
    """Explain why ``plugin_version`` cannot run on ``host_version``, or None when it can."""
    if is_spi_compatible(plugin_version, host_version):
        return None
    plugin = parse_spi_version(plugin_version)
    host = parse_spi_version(host_version)
    if plugin is None:
        return "is not a MAJOR.MINOR[.PATCH] version"
    if host is not None and plugin[0] != host[0]:
        return f"targets SPI major version {plugin[0]}"
    return "needs a newer minor SPI version than the host provides"
