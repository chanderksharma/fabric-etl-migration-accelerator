"""Per-entry-point load outcomes and their distribution provenance."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict

from etl_migration_core.contracts.manifest import ExtensionManifest

logger = logging.getLogger("etl_migration_core.plugins")

PluginErrorMode = Literal["raise", "record"]
_MAX_DETAIL_CHARS = 300


class PluginLoadResult(BaseModel):
    """Outcome of loading one installed entry point."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    group: str
    name: str
    status: Literal["loaded", "failed", "skipped"]
    provides: str | None = None
    detail: str | None = None
    distribution: str | None = None
    distribution_version: str | None = None
    manifest: ExtensionManifest | None = None
    warnings: tuple[str, ...] = ()


def fault_detail(error: BaseException) -> str:
    """Summarize an exception without a traceback so it is safe to show to users."""
    message = " ".join(str(error).split())
    text = f"{type(error).__name__}: {message}" if message else type(error).__name__
    return text if len(text) <= _MAX_DETAIL_CHARS else text[: _MAX_DETAIL_CHARS - 1] + "…"


@dataclass(frozen=True, slots=True)
class EntryPointProvenance:
    """Distribution identity of one entry point, used to build load results."""

    group: str
    name: str
    distribution: str | None = None
    distribution_version: str | None = None

    @classmethod
    def of(cls, entry_point: object, group: str) -> EntryPointProvenance:
        """Read the owning distribution when the entry point exposes it."""
        distribution = getattr(entry_point, "dist", None)
        return cls(
            group=group,
            name=str(getattr(entry_point, "name", "")),
            distribution=getattr(distribution, "name", None),
            distribution_version=getattr(distribution, "version", None),
        )

    def loaded(
        self,
        provides: str,
        *,
        manifest: ExtensionManifest | None = None,
        warnings: tuple[str, ...] = (),
    ) -> PluginLoadResult:
        for warning in warnings:
            logger.warning("Plugin %s/%s: %s", self.group, self.name, warning)
        return self._result("loaded", provides=provides, manifest=manifest, warnings=warnings)

    def skipped(self, reason: str) -> PluginLoadResult:
        return self._result("skipped", detail=reason)

    def failed(self, error: BaseException) -> PluginLoadResult:
        logger.warning(
            "Plugin %s/%s failed to load: %s", self.group, self.name, fault_detail(error)
        )
        return self._result("failed", detail=fault_detail(error))

    def _result(
        self,
        status: Literal["loaded", "failed", "skipped"],
        *,
        provides: str | None = None,
        detail: str | None = None,
        manifest: ExtensionManifest | None = None,
        warnings: tuple[str, ...] = (),
    ) -> PluginLoadResult:
        return PluginLoadResult(
            group=self.group,
            name=self.name,
            status=status,
            provides=provides,
            detail=detail,
            distribution=self.distribution,
            distribution_version=self.distribution_version,
            manifest=manifest,
            warnings=warnings,
        )
