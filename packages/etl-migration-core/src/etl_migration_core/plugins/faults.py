"""One fault model shared by the source, target, and pricing registries."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from pydantic import BaseModel, ConfigDict

from etl_migration_core.contracts.manifest import ExtensionKind

DOCUMENTED_OUTCOMES: tuple[type[BaseException], ...] = (ValueError, OSError)
"""Exceptions an extension may raise on purpose; everything else is a fault."""


class ExtensionFaultError(ValueError):
    """An extension raised an unexpected exception or returned invalid data.

    Registry-specific subclasses (``SourceAdapterFaultError``, ``TargetProviderFaultError``,
    ``PricingProviderFaultError``) keep their historical constructors and attributes.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: ExtensionKind,
        extension_id: str,
        stage: str,
        detail: str,
    ) -> None:
        super().__init__(message)
        self.kind: ExtensionKind = kind
        self.extension_id = extension_id
        self.stage = stage
        self.detail = detail

    def fault(self) -> ExtensionFault:
        """Return a serializable record of this fault."""
        return ExtensionFault(
            kind=self.kind, extension_id=self.extension_id, stage=self.stage, detail=self.detail
        )


class ExtensionFault(BaseModel):
    """Serializable record of one extension fault."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ExtensionKind
    extension_id: str
    stage: str
    detail: str


class RegistryFrozenError(RuntimeError):
    """A registry was changed after it was frozen."""


@contextmanager
def guard_extension(
    to_fault: Callable[[Exception], ExtensionFaultError],
    *,
    passthrough: tuple[type[BaseException], ...] = DOCUMENTED_OUTCOMES,
) -> Iterator[None]:
    """Convert unexpected extension exceptions into the registry's fault error.

    Exceptions in ``passthrough`` are documented outcomes and propagate unchanged.
    """
    try:
        yield
    except passthrough:
        raise
    except Exception as error:
        raise to_fault(error) from error
