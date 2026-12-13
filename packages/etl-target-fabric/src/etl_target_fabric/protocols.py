"""Fabric-owned optional provider protocols that are not part of the neutral core SPI."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from etl_migration_core.contracts.spi import TargetEvaluation


@runtime_checkable
class AlteryxPathTargetEvaluator(Protocol):
    """Optional legacy evaluation for providers that accept staged Alteryx paths.

    Moved here from ``etl_migration_core.contracts.spi`` (which keeps a deprecated
    re-export) because it is specific to the Alteryx-to-Fabric legacy route.
    """

    def evaluate_alteryx_path(
        self,
        path: Path,
        *,
        unsupported_tools: Sequence[str],
        default_target: str,
        default_components: Sequence[str],
        default_reason: str,
    ) -> TargetEvaluation: ...
