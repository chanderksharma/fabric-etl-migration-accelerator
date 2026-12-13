"""Admission limits shared by the run service and the API: queue depth and free disk space."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from accelerator.runtime import metrics

logger = logging.getLogger(__name__)


class QueueFullError(ValueError):
    """Too many runs or generation jobs are already queued or running (HTTP 429)."""


class InsufficientStorageError(ValueError):
    """The volume holding state or staging data is below the free-space floor (HTTP 507)."""


def ensure_free_space(path: Path, min_free_bytes: int, *, operation: str) -> None:
    """Refuse ``operation`` when the volume holding ``path`` has less than the floor free."""
    if min_free_bytes <= 0:
        return
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    if free < min_free_bytes:
        metrics.REJECTED_SUBMISSIONS.inc(reason="disk_space", operation=operation)
        logger.warning(
            "Refusing %s: %d bytes free, below the %d-byte floor", operation, free, min_free_bytes
        )
        raise InsufficientStorageError(
            f"Not enough free disk space to {operation}; free space and try again"
        )
