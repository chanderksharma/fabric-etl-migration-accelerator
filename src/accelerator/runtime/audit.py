"""Append-only audit trail of state-changing operator actions."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping

from pydantic import BaseModel

from accelerator.runtime.db import DB_ERRORS
from accelerator.runtime.principal import current_principal
from accelerator.runtime.store import RunStore
from accelerator.settings import Settings, current_log_context

logger = logging.getLogger(__name__)
MAX_AUDIT_PAGE = 500
_RECORD_ERRORS: tuple[type[Exception], ...] = (*DB_ERRORS, ValueError)


class AuditEvent(BaseModel):
    """One recorded action. ``details`` never carries secrets or source content."""

    id: int
    created_at: float
    actor: str
    request_id: str | None = None
    action: str
    run_id: str | None = None
    details: dict[str, object]


class AuditEventPage(BaseModel):
    total: int
    limit: int
    offset: int
    events: list[AuditEvent]


def environment_actor() -> str:
    """Resolve the coarse actor from the deployment mode; invalid settings read as local."""
    try:
        return Settings.from_environment().audit_actor
    except ValueError:
        return "local"


def current_actor() -> str:
    """The authenticated server-mode caller when one is bound, else the deployment actor."""
    principal = current_principal()
    if principal is not None and principal.auth_method in {"oidc", "static_token"}:
        return principal.subject
    return environment_actor()


class AuditLog:
    """Record and page audit events in the run store's ``audit_events`` table."""

    def __init__(self, store: RunStore, actor: Callable[[], str] = current_actor) -> None:
        self._store = store
        self._actor = actor

    def record(
        self,
        action: str,
        *,
        run_id: str | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        """Append one event; a failure to audit is logged and never fails the action itself."""
        payload = json.dumps(dict(details or {}), sort_keys=True, default=str)
        request_id = current_log_context().get("request_id")
        try:
            with self._store.connection() as connection:
                connection.execute(
                    """INSERT INTO audit_events
                    (created_at, actor, request_id, action, run_id, details)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (time.time(), self._actor(), request_id, action, run_id, payload),
                )
        except _RECORD_ERRORS:
            logger.exception("Failed to record audit event %s", action)

    def page(self, *, limit: int = 100, offset: int = 0) -> AuditEventPage:
        """Return events newest-first."""
        bounded_limit = max(1, min(limit, MAX_AUDIT_PAGE))
        bounded_offset = max(0, offset)
        with self._store.connection() as connection:
            total = int(connection.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0])
            rows = connection.execute(
                """SELECT id, created_at, actor, request_id, action, run_id, details
                FROM audit_events ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?""",
                (bounded_limit, bounded_offset),
            ).fetchall()
        return AuditEventPage(
            total=total,
            limit=bounded_limit,
            offset=bounded_offset,
            events=[
                AuditEvent(
                    id=row["id"],
                    created_at=row["created_at"],
                    actor=row["actor"],
                    request_id=row["request_id"],
                    action=row["action"],
                    run_id=row["run_id"],
                    details=json.loads(row["details"] or "{}"),
                )
                for row in rows
            ],
        )
