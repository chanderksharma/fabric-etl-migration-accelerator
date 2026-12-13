"""Backend-neutral boundary between the run services and their SQL database.

Callers write one SQL dialect: SQLite's, with ``?`` placeholders. It is the subset both
backends share (``ON CONFLICT ... DO UPDATE SET col=excluded.col``, partial indexes,
``LIMIT ? OFFSET ?``); the PostgreSQL backend translates placeholders and ``IS ?``. The few
statements that cannot be portable go through a :class:`StateBackend` method instead:

* ``lock(connection, name)`` serializes writers for one purpose inside the current
  transaction: ``BEGIN IMMEDIATE`` on SQLite, a transaction-scoped advisory lock on
  PostgreSQL. Queue admission uses it so the queue cap holds across replicas.
* ``claim_suffix`` is appended to a claim ``SELECT``: nothing on SQLite (the database is
  already write-locked), ``FOR UPDATE SKIP LOCKED`` on PostgreSQL so concurrent claimers
  never wait on, or take, the same row.
* ``exclusive(name)`` is a session-scoped try-lock so one worker in a fleet runs retention.
* ``notify(connection, payload)`` wakes idle workers on other replicas when work is queued.

JSON payloads are stored as text on both backends so they round-trip byte for byte.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager
from typing import Any, Literal, Protocol

BackendName = Literal["sqlite", "postgres"]
WORK_CHANNEL = "accelerator_work"


def _database_errors() -> tuple[type[Exception], ...]:
    try:
        import psycopg
    except ImportError:
        return (sqlite3.Error,)
    return (sqlite3.Error, psycopg.Error)


# Every exception a state backend raises for a database fault (not a caller error).
DB_ERRORS: tuple[type[Exception], ...] = _database_errors()


class SchemaVersionError(RuntimeError):
    """The database schema is not the one this build expects."""


class StateCursor(Protocol):
    @property
    def rowcount(self) -> int: ...

    def fetchone(self) -> Any: ...

    def fetchall(self) -> list[Any]: ...

    def __iter__(self) -> Iterator[Any]: ...


class StateConnection(Protocol):
    """The part of a DB-API connection the run services use; rows index by name and position."""

    def execute(self, sql: str, parameters: Any = ..., /) -> StateCursor: ...

    def executemany(self, sql: str, parameters: Iterable[Any], /) -> StateCursor: ...


class WorkListener(Protocol):
    """Blocks until another process announces queued work, or the timeout passes."""

    def wait(self, timeout: float) -> bool: ...

    def close(self) -> None: ...


class StateBackend(Protocol):
    name: BackendName
    claim_suffix: str
    # Reads the applied schema version on a pooled connection (readiness probes).
    schema_version_sql: str

    @property
    def closed(self) -> bool: ...

    def close(self) -> None: ...

    def connection(self) -> AbstractContextManager[StateConnection]: ...

    def lock(self, connection: StateConnection, name: str) -> None: ...

    def begin_claim(self, connection: StateConnection) -> None: ...

    def notify(self, connection: StateConnection, payload: str) -> None: ...

    def exclusive(self, name: str) -> AbstractContextManager[bool]: ...

    def schema_version(self) -> int: ...

    def migrate(self) -> int: ...

    def compact(self) -> None: ...

    def listener(self) -> WorkListener | None: ...
