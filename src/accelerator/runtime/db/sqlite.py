"""SQLite state backend: one WAL database file, pooled connections, ``BEGIN IMMEDIATE`` locks.

This is the local, desktop, and single-server backend and behaves exactly as the run store
always has. It serves one host: workers in other processes on the same host are safe (claims
are serialized by the database write lock) but there is no cross-host coordination.
"""

from __future__ import annotations

import sqlite3
import weakref
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from threading import RLock

from accelerator.runtime.db.base import BackendName, StateConnection, WorkListener
from accelerator.runtime.db.sqlite_schema import LATEST_SCHEMA_VERSION, MIGRATIONS

MAX_IDLE_CONNECTIONS = 8
BUSY_TIMEOUT_SECONDS = 30


def _close_connections(idle: list[sqlite3.Connection]) -> None:
    """Close every pooled handle; safe to call concurrently with the finalizer."""
    while True:
        try:
            connection = idle.pop()
        except IndexError:
            return
        connection.close()


class SqliteState:
    """Thread-safe SQLite access with pooled connections and ordered schema migrations."""

    name: BackendName = "sqlite"
    claim_suffix = ""
    schema_version_sql = "PRAGMA user_version"

    def __init__(self, database: Path, *, max_idle_connections: int = MAX_IDLE_CONNECTIONS) -> None:
        self.database = database
        self._max_idle = max_idle_connections
        self._lock = RLock()
        self._idle: list[sqlite3.Connection] = []
        self._closed = False
        # Closes pooled handles when an unclosed backend is garbage collected.
        weakref.finalize(self, _close_connections, self._idle)

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Close idle connections; connections still checked out close on release."""
        with self._lock:
            self._closed = True
        _close_connections(self._idle)

    def _open(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database, timeout=BUSY_TIMEOUT_SECONDS, check_same_thread=False
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    def schema_version(self) -> int:
        with closing(self._open()) as connection:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self) -> int:
        with closing(self._open()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            try:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if not 0 <= version <= LATEST_SCHEMA_VERSION:
                    raise ValueError("Unsupported run database schema version")
                for target, migrate in MIGRATIONS:
                    if version < target:
                        migrate(connection)
                        connection.execute(f"PRAGMA user_version={target}")
                        version = target
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return int(version)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a pooled connection inside a transaction that commits or rolls back."""
        with self._lock:
            if self._closed:
                raise ValueError("Run store is closed")
            connection = self._idle.pop() if self._idle else None
        if connection is None:
            connection = self._open()
        try:
            with connection:
                yield connection
        except BaseException:
            connection.close()
            raise
        with self._lock:
            if not self._closed and len(self._idle) < self._max_idle:
                self._idle.append(connection)
                return
        connection.close()

    def lock(self, connection: StateConnection, name: str) -> None:
        """Take the database write lock now, so reads before the write cannot go stale."""
        connection.execute("BEGIN IMMEDIATE")

    def begin_claim(self, connection: StateConnection) -> None:
        """Claims run under the database write lock; nothing else can claim meanwhile."""
        connection.execute("BEGIN IMMEDIATE")

    def notify(self, connection: StateConnection, payload: str) -> None:
        """Workers share the process (or poll the file); there is nobody else to wake."""

    @contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        """One host runs one retention schedule; the write lock serializes the rest."""
        yield True

    def listener(self) -> WorkListener | None:
        return None

    def compact(self) -> None:
        with closing(
            sqlite3.connect(self.database, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        ) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("VACUUM")
