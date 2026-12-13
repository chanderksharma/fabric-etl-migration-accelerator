"""Which state backend a process opens, and how."""

from __future__ import annotations

import socket
from dataclasses import dataclass

from accelerator.runtime.db.base import BackendName
from accelerator.settings import DEFAULT_DB_POOL_SIZE, Settings

DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_STATEMENT_TIMEOUT_MS = 120_000


@dataclass(frozen=True, slots=True)
class StateConfig:
    """SQLite under the state directory by default; PostgreSQL for scale-out.

    SQLite always migrates on open, as it always has. PostgreSQL migrates on open only with
    ``auto_migrate``; otherwise opening fails fast unless ``tool db migrate`` already ran.
    """

    backend: BackendName = "sqlite"
    database_url: str | None = None
    pool_size: int = DEFAULT_DB_POOL_SIZE
    application_name: str = "accelerator"
    auto_migrate: bool = False
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS

    @classmethod
    def from_settings(cls, settings: Settings) -> StateConfig:
        instance = settings.instance_id or socket.gethostname() or "local"
        return cls(
            backend=settings.state_backend,
            database_url=settings.database_url,
            pool_size=settings.db_pool_size,
            application_name=f"accelerator-{settings.role}-{instance}"[:63],
            auto_migrate=settings.db_auto_migrate,
        )
