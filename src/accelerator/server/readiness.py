"""Extra readiness checks that ``/readyz`` runs after the built-in database check.

A check is a callable that raises when its dependency is unavailable; register it once at
startup, for example the shared object store when files live in Azure Blob Storage.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

ReadinessCheck = Callable[[], None]
readiness_checks: dict[str, ReadinessCheck] = {}
logger = logging.getLogger("accelerator.server.api")


def register_readiness_check(name: str, check: ReadinessCheck) -> None:
    """Add or replace the check called ``name``."""
    readiness_checks[name] = check


def unregister_readiness_check(name: str) -> None:
    readiness_checks.pop(name, None)


def failed_readiness_checks() -> list[str]:
    """Run every registered check; return the names that failed, logging why."""
    failed: list[str] = []
    for name, check in list(readiness_checks.items()):
        try:
            check()
        except Exception:
            logger.exception("Readiness check %s failed", name)
            failed.append(name)
    return failed
