"""Declarative identity of one loaded source, target, or pricing extension."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ExtensionKind = Literal["source", "target", "pricing"]


class ExtensionManifest(BaseModel):
    """What the host knows about an extension: identity, versions, provenance, capabilities.

    ``spi_version`` is None when the extension does not declare one; the host then assumes
    the baseline SPI (``1.0.0``). ``distribution`` and ``distribution_version`` come from the
    installed package metadata and are None for in-process (built-in or test) registrations.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    kind: ExtensionKind
    spi_version: str | None = Field(default=None, max_length=64)
    provider_version: str = Field(min_length=1, max_length=64)
    distribution: str | None = Field(default=None, max_length=256)
    distribution_version: str | None = Field(default=None, max_length=128)
    capabilities: tuple[str, ...] = ()
