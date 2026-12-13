"""State backends behind the run store: SQLite (local) and PostgreSQL (scale-out)."""

from __future__ import annotations

from pathlib import Path

from accelerator.runtime.db.base import (
    DB_ERRORS,
    WORK_CHANNEL,
    BackendName,
    SchemaVersionError,
    StateBackend,
    StateConnection,
    StateCursor,
    WorkListener,
)
from accelerator.runtime.db.config import StateConfig
from accelerator.runtime.db.sqlite import SqliteState
from accelerator.runtime.db.sqlite_schema import LATEST_SCHEMA_VERSION

__all__ = [
    "DB_ERRORS",
    "LATEST_SCHEMA_VERSION",
    "WORK_CHANNEL",
    "BackendName",
    "SchemaVersionError",
    "StateBackend",
    "StateConfig",
    "StateConnection",
    "StateCursor",
    "WorkListener",
    "applied_schema_version",
    "open_state",
]


def _require_current(backend: StateBackend) -> None:
    version = backend.schema_version()
    if version < LATEST_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"The PostgreSQL state schema is at version {version} but this build needs "
            f"{LATEST_SCHEMA_VERSION}. Run `tool db migrate` (or set "
            "ACCELERATOR_DB_AUTO_MIGRATE=true on one replica) and restart."
        )
    if version > LATEST_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"The PostgreSQL state schema is at version {version}, newer than this build "
            f"supports ({LATEST_SCHEMA_VERSION}); upgrade the accelerator"
        )


def applied_schema_version(config: StateConfig, root: Path) -> int:
    """Read the schema version without migrating or checking it."""
    if config.backend == "sqlite":
        root.mkdir(parents=True, exist_ok=True)
        sqlite = SqliteState(root / "runs.db")
        try:
            return sqlite.schema_version()
        finally:
            sqlite.close()
    from accelerator.runtime.db.postgres import PostgresState

    postgres = PostgresState(config)
    try:
        return postgres.schema_version()
    finally:
        postgres.close()


def open_state(config: StateConfig, root: Path, *, migrate: bool | None = None) -> StateBackend:
    """Open and schema-check a backend; ``migrate`` overrides ``config.auto_migrate``."""
    if config.backend == "sqlite":
        sqlite = SqliteState(root / "runs.db")
        sqlite.migrate()
        return sqlite
    from accelerator.runtime.db.postgres import PostgresState

    postgres = PostgresState(config)
    try:
        if config.auto_migrate if migrate is None else migrate:
            postgres.migrate()
        else:
            _require_current(postgres)
        postgres.open()
    except BaseException:
        postgres.close()
        raise
    return postgres
