"""PostgreSQL state backend for scale-out: shared by every API and worker replica.

Requires the ``scale-out`` extra (psycopg 3 and psycopg-pool). Connections come from a
bounded pool sized by ``ACCELERATOR_DB_POOL_SIZE``; each carries a connect timeout, a
statement timeout, and ``application_name=accelerator-<role>-<instance>`` so operators can
attribute sessions in ``pg_stat_activity``.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from accelerator.runtime.db.base import (
    WORK_CHANNEL,
    BackendName,
    SchemaVersionError,
    StateConnection,
)
from accelerator.runtime.db.config import StateConfig
from accelerator.runtime.db.postgres_schema import MIGRATIONS

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)
LATEST_SCHEMA_VERSION = MIGRATIONS[-1][0]
POOL_CHECKOUT_TIMEOUT_SECONDS = 30.0
_LITERAL = re.compile(r"('(?:[^']|'')*')")
_IS_PARAMETER = re.compile(r"\bIS\s+\?", re.IGNORECASE)


@lru_cache(maxsize=512)
def translate(sql: str, parameters: bool) -> str:
    """Rewrite the shared SQLite dialect for psycopg, leaving string literals untouched.

    ``?`` becomes ``%s``; ``IS ?`` (SQLite's null-safe equality) becomes
    ``IS NOT DISTINCT FROM %s``; a literal ``%`` is escaped when psycopg will interpolate.
    """
    parts = _LITERAL.split(sql)
    for index in range(0, len(parts), 2):
        part = _IS_PARAMETER.sub("IS NOT DISTINCT FROM ?", parts[index])
        if parameters:
            part = part.replace("%", "%%")
        parts[index] = part.replace("?", "%s")
    return "".join(parts)


def advisory_key(name: str) -> int:
    """A stable signed 64-bit advisory-lock key for one named purpose."""
    digest = hashlib.sha256(f"accelerator:{name}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class PgRow:
    """A result row readable by column name or position, like :class:`sqlite3.Row`."""

    __slots__ = ("_index", "_values")

    def __init__(self, values: Sequence[Any], index: dict[str, int]) -> None:
        self._values = tuple(values)
        self._index = index

    def __getitem__(self, key: int | str) -> Any:
        if isinstance(key, str):
            return self._values[self._index[key]]
        return self._values[key]

    def keys(self) -> list[str]:
        return list(self._index)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"PgRow({dict(zip(self._index, self._values, strict=True))!r})"


def _row_factory(cursor: Any) -> Any:
    description = cursor.description or ()
    index = {column.name: position for position, column in enumerate(description)}
    return lambda values: PgRow(values, index)


def _scalar(raw: psycopg.Connection[Any], sql: str, parameters: tuple[Any, ...] = ()) -> Any:
    row = raw.execute(sql, parameters or None).fetchone()
    return None if row is None else row[0]


class PgConnection:
    """Adapts a psycopg connection to the shared ``?``-placeholder dialect."""

    def __init__(self, raw: psycopg.Connection[Any]) -> None:
        self.raw = raw

    def execute(self, sql: str, parameters: Any = (), /) -> Any:
        values = tuple(parameters) if parameters else None
        cursor = self.raw.cursor()
        cursor.execute(translate(sql, values is not None), values)
        return cursor

    def executemany(self, sql: str, parameters: Iterable[Any], /) -> Any:
        rows = [tuple(row) for row in parameters]
        cursor = self.raw.cursor()
        if rows:
            cursor.executemany(translate(sql, True), rows)
        return cursor


class _NotificationListener:
    """A dedicated autocommit session that LISTENs for queued-work notifications."""

    def __init__(self, state: PostgresState) -> None:
        self._state = state
        self._raw: psycopg.Connection[Any] | None = None

    def wait(self, timeout: float) -> bool:
        import psycopg

        try:
            if self._raw is None or self._raw.closed:
                self._raw = self._state.connect(autocommit=True)
                self._raw.execute(f"LISTEN {WORK_CHANNEL}")
            for _notification in self._raw.notifies(timeout=timeout, stop_after=1):
                return True
            return False
        except psycopg.Error:
            logger.warning("Work notifications unavailable; falling back to polling")
            self.close()
            time.sleep(max(0.0, min(timeout, 5.0)))
            return False

    def close(self) -> None:
        raw, self._raw = self._raw, None
        if raw is not None:
            with suppress(Exception):
                raw.close()


class PostgresState:
    """Pooled PostgreSQL access with row-locking claims and advisory-locked migrations."""

    name: BackendName = "postgres"
    claim_suffix = " FOR UPDATE SKIP LOCKED"
    schema_version_sql = "SELECT version FROM schema_version WHERE id = 1"

    def __init__(self, config: StateConfig) -> None:
        if not config.database_url:
            raise ValueError("ACCELERATOR_STATE_BACKEND=postgres requires ACCELERATOR_DATABASE_URL")
        try:
            from psycopg_pool import ConnectionPool
        except ImportError as error:
            raise RuntimeError(
                "The PostgreSQL state backend needs the scale-out extra: "
                "pip install 'fabric-etl-migration-accelerator[scale-out]'"
            ) from error
        self._conninfo = config.database_url
        self._connect_options: dict[str, Any] = {
            "application_name": config.application_name[:63],
            "connect_timeout": max(1, round(config.connect_timeout_seconds)),
            "options": f"-c statement_timeout={config.statement_timeout_ms}",
        }
        self._closed = False
        self._pool: ConnectionPool[Any] = ConnectionPool(
            self._conninfo,
            min_size=1,
            max_size=config.pool_size,
            kwargs={**self._connect_options, "row_factory": _row_factory},
            timeout=POOL_CHECKOUT_TIMEOUT_SECONDS,
            check=ConnectionPool.check_connection,
            name=config.application_name,
            open=False,
        )

    def connect(self, *, autocommit: bool = False) -> psycopg.Connection[Any]:
        """Open an unpooled session, for migrations, try-locks, and LISTEN."""
        import psycopg

        return psycopg.connect(
            self._conninfo,
            autocommit=autocommit,
            row_factory=_row_factory,
            **self._connect_options,
        )

    def open(self) -> None:
        self._pool.open(wait=False)

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True
        self._pool.close()

    @contextmanager
    def connection(self) -> Iterator[PgConnection]:
        """Yield a pooled connection inside a transaction that commits or rolls back."""
        if self._closed:
            raise ValueError("Run store is closed")
        with self._pool.connection() as raw:
            try:
                yield PgConnection(raw)
            except BaseException:
                with suppress(Exception):
                    raw.rollback()
                raise
            raw.commit()

    def lock(self, connection: StateConnection, name: str) -> None:
        """Serialize this transaction with others taking the same lock until it ends."""
        connection.execute("SELECT pg_advisory_xact_lock(?)", (advisory_key(name),))

    def begin_claim(self, connection: StateConnection) -> None:
        """Claims lock only their rows (``claim_suffix``), so claimers run concurrently."""

    def notify(self, connection: StateConnection, payload: str) -> None:
        """Wake listening workers when this transaction commits."""
        connection.execute("SELECT pg_notify(?, ?)", (WORK_CHANNEL, payload))

    @contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        """Yield whether this session won a fleet-wide try-lock, held until the block ends."""
        key = advisory_key(name)
        with self.connect(autocommit=True) as raw:
            acquired = bool(_scalar(raw, "SELECT pg_try_advisory_lock(%s)", (key,)))
            try:
                yield acquired
            finally:
                if acquired:
                    with suppress(Exception):
                        raw.execute("SELECT pg_advisory_unlock(%s)", (key,))

    def listener(self) -> _NotificationListener:
        return _NotificationListener(self)

    def schema_version(self) -> int:
        with self.connect(autocommit=True) as raw:
            if _scalar(raw, "SELECT to_regclass('schema_version')") is None:
                return 0
            row = raw.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
        return 0 if row is None else int(row[0])

    def migrate(self) -> int:
        """Apply pending steps once, even when replicas start together."""
        with self.connect() as raw:
            raw.execute("SELECT pg_advisory_xact_lock(%s)", (advisory_key("migrate"),))
            raw.execute(
                """CREATE TABLE IF NOT EXISTS schema_version (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    version INTEGER NOT NULL
                )"""
            )
            row = raw.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
            version = 0 if row is None else int(row[0])
            if version > LATEST_SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"The database schema is version {version}, newer than this build "
                    f"supports ({LATEST_SCHEMA_VERSION}); upgrade the accelerator"
                )
            for target, statements in MIGRATIONS:
                if version < target:
                    for statement in statements:
                        raw.execute(statement)
                    raw.execute(
                        """INSERT INTO schema_version (id, version) VALUES (1, %s)
                        ON CONFLICT (id) DO UPDATE SET version = excluded.version""",
                        (target,),
                    )
                    logger.info("PostgreSQL state schema migrated to version %d", target)
                    version = target
            raw.commit()
        return version

    def compact(self) -> None:
        """Autovacuum reclaims space on PostgreSQL."""
