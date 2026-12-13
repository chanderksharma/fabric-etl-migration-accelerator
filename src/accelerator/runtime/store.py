"""SQLite persistence for run state, derived results, caches, and retention."""

from __future__ import annotations

import shutil
import sqlite3
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from threading import RLock
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel

from accelerator.runtime.principal import RunScope

LATEST_SCHEMA_VERSION = 15
LEGACY_OWNER = "legacy"
MAX_IDLE_CONNECTIONS = 8
CACHE_TOUCH_INTERVAL_SECONDS = 24 * 60 * 60
TERMINAL_STATUSES = ("completed", "failed", "cancelled")

# Request-scoped scratch directories created below the state root. They are removed when
# the request finishes, so one older than a day was left behind by a crashed process.
STAGING_PREFIXES = (
    "candidate-package-",
    "candidate-preview-",
    "workflow-package-",
    "deployment-plan-",
)
STALE_STAGING_SECONDS = 24 * 60 * 60

CacheTable = Literal["cache", "ir_cache"]
_CACHE_VALUE_COLUMNS: dict[CacheTable, str] = {"cache": "result", "ir_cache": "package_json"}


class GarbageReport(BaseModel):
    """What a retention pass removed, or would remove when ``dry_run`` is true."""

    dry_run: bool
    runs_deleted: int = 0
    snapshots_deleted: int = 0
    publications_deleted: int = 0
    cache_rows_deleted: int = 0
    staging_dirs_deleted: int = 0
    bytes_freed: int = 0


def _create_baseline(connection: sqlite3.Connection) -> None:
    """Schema 4 exactly as the last release created it.

    Databases in the field contain these tables and nothing else, so never edit this step:
    add a new one instead.
    """
    for statement in (
        "CREATE TABLE IF NOT EXISTS snapshots (id TEXT PRIMARY KEY, preview TEXT NOT NULL)",
        """CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY, snapshot TEXT NOT NULL, status TEXT NOT NULL,
            epoch INTEGER NOT NULL DEFAULT 0, lease REAL NOT NULL DEFAULT 0,
            processed INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL,
            cache_hits INTEGER NOT NULL DEFAULT 0, error TEXT, result TEXT
        )""",
        "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, result TEXT NOT NULL)",
        """CREATE TABLE IF NOT EXISTS capacity_inputs (
            run_id TEXT NOT NULL,
            workflow_path TEXT NOT NULL,
            input_json TEXT NOT NULL,
            PRIMARY KEY (run_id, workflow_path)
        )""",
        """CREATE TABLE IF NOT EXISTS capacity_settings (
            run_id TEXT PRIMARY KEY,
            settings_json TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS target_evaluations (
            run_id TEXT NOT NULL,
            platform_id TEXT NOT NULL,
            provider_version TEXT NOT NULL,
            evaluations_json TEXT NOT NULL,
            PRIMARY KEY (run_id, platform_id)
        )""",
        """CREATE TABLE IF NOT EXISTS neutral_assessments (
            run_id TEXT PRIMARY KEY,
            assessment_json TEXT NOT NULL
        )""",
    ):
        connection.execute(statement)


def _add_column(connection: sqlite3.Connection, table: str, definition: str) -> None:
    name = definition.split()[0]
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    if name not in columns:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")


def _add_ir_cache_and_retention(connection: sqlite3.Connection) -> None:
    """Add the canonical IR cache, then track run attempts and object age.

    Legacy rows start their retention clock now. The cache table is created here rather than
    in the baseline because released schema-4 databases do not have it.
    """
    connection.execute(
        """CREATE TABLE IF NOT EXISTS ir_cache (
            key TEXT PRIMARY KEY,
            package_json TEXT NOT NULL
        )"""
    )
    now = time.time()
    _add_column(connection, "runs", "attempts INTEGER NOT NULL DEFAULT 0")
    for table, column in (
        ("runs", "created_at"),
        ("snapshots", "created_at"),
        ("cache", "last_used"),
        ("ir_cache", "last_used"),
    ):
        _add_column(connection, table, f"{column} REAL NOT NULL DEFAULT 0")
        connection.execute(f"UPDATE {table} SET {column}=? WHERE {column}=0", (now,))
    connection.execute("CREATE INDEX IF NOT EXISTS runs_status ON runs (status)")


def _add_run_timings(connection: sqlite3.Connection) -> None:
    """Persist per-stage durations so slow runs can be explained after the fact."""
    _add_column(connection, "runs", "timings TEXT")


def _add_generation_jobs(connection: sqlite3.Connection) -> None:
    """Add durable generation jobs.

    Candidates stay in the generic cache, not this table's writer.
    """
    connection.execute(
        """CREATE TABLE IF NOT EXISTS generation_jobs (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            target TEXT NOT NULL,
            status TEXT NOT NULL,
            epoch INTEGER NOT NULL DEFAULT 0,
            lease REAL NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL DEFAULT 0,
            error TEXT,
            result TEXT
        )"""
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS generation_jobs_status ON generation_jobs (status, lease)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS generation_jobs_run ON generation_jobs (run_id)"
    )


def _add_run_assessment_basis(connection: sqlite3.Connection) -> None:
    """Record how a run's Fabric routing was decided.

    Runs stored before this step have no value: their results were routed with the
    compilers during assessment and are kept as they are.
    """
    _add_column(connection, "runs", "assessment_basis TEXT")


def _add_source_capacity_results(connection: sqlite3.Connection) -> None:
    """Persist optional source-plugin capacity estimates per run."""
    connection.execute(
        """CREATE TABLE IF NOT EXISTS source_capacity_results (
            run_id TEXT NOT NULL,
            source_path TEXT NOT NULL,
            adapter_id TEXT NOT NULL,
            result_json TEXT NOT NULL,
            PRIMARY KEY (run_id, source_path, adapter_id)
        )"""
    )


def _add_run_business_metadata(connection: sqlite3.Connection) -> None:
    """Persist optional per-workflow business-domain and owner overrides."""
    _add_column(connection, "runs", "business_domains TEXT NOT NULL DEFAULT '{}'")
    _add_column(connection, "runs", "business_owners TEXT NOT NULL DEFAULT '{}'")


def _add_feature_flags(connection: sqlite3.Connection) -> None:
    """Persist explicit overrides for global optional-feature defaults."""
    connection.execute(
        """CREATE TABLE IF NOT EXISTS feature_flags (
            key TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
        )"""
    )


def _add_pricing_config(connection: sqlite3.Connection) -> None:
    """Persist optional administrator overrides for organization pricing discounts."""
    connection.execute(
        """CREATE TABLE IF NOT EXISTS pricing_config (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL
        )"""
    )


def _dedupe_active_generation_jobs(connection: sqlite3.Connection) -> None:
    """Allow one queued or running generation job per run and target.

    Older duplicates are cancelled first (the oldest active job wins) so the unique index
    can be created on databases that already contain them.
    """
    connection.execute(
        """UPDATE generation_jobs SET status='cancelled', epoch=epoch+1, lease=0
        WHERE status IN ('queued', 'running') AND EXISTS (
            SELECT 1 FROM generation_jobs AS older
            WHERE older.run_id = generation_jobs.run_id
            AND older.target = generation_jobs.target
            AND older.status IN ('queued', 'running')
            AND (older.created_at < generation_jobs.created_at
                OR (older.created_at = generation_jobs.created_at
                    AND older.id < generation_jobs.id))
        )"""
    )
    connection.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS generation_jobs_active
        ON generation_jobs (run_id, target) WHERE status IN ('queued', 'running')"""
    )


def _add_audit_events(connection: sqlite3.Connection) -> None:
    """Add the append-only audit trail of state-changing operator actions."""
    connection.execute(
        """CREATE TABLE IF NOT EXISTS audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at REAL NOT NULL,
            actor TEXT NOT NULL,
            request_id TEXT,
            action TEXT NOT NULL,
            run_id TEXT,
            details TEXT NOT NULL DEFAULT '{}'
        )"""
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS audit_events_created ON audit_events (created_at, id)"
    )
    for operation in ("UPDATE", "DELETE"):
        connection.execute(
            f"""CREATE TRIGGER IF NOT EXISTS audit_events_no_{operation.lower()}
            BEFORE {operation} ON audit_events
            BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END"""
        )


def _add_run_ownership(connection: sqlite3.Connection) -> None:
    """Record who created each run and in which tenant.

    Runs stored before this step belong to nobody: they are marked ``legacy`` with no
    tenant, which in server mode makes them visible to administrators only. Generation jobs
    are always reached through their run, so they inherit its ownership.
    """
    _add_column(connection, "runs", "owner_subject TEXT")
    _add_column(connection, "runs", "tenant_id TEXT")
    connection.execute(
        "UPDATE runs SET owner_subject=? WHERE owner_subject IS NULL", (LEGACY_OWNER,)
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS runs_owner ON runs (tenant_id, owner_subject, created_at)"
    )


# Ordered, append-only. Each step is idempotent so a partially applied step can be retried,
# and a step that has shipped must never change: add a new one instead.
MIGRATIONS: tuple[tuple[int, Callable[[sqlite3.Connection], None]], ...] = (
    (4, _create_baseline),
    (5, _add_ir_cache_and_retention),
    (6, _add_run_timings),
    (7, _add_generation_jobs),
    (8, _add_run_assessment_basis),
    (9, _add_source_capacity_results),
    (10, _add_run_business_metadata),
    (11, _add_feature_flags),
    (12, _add_pricing_config),
    (13, _dedupe_active_generation_jobs),
    (14, _add_audit_events),
    (15, _add_run_ownership),
)


def _close_connections(idle: list[sqlite3.Connection]) -> None:
    """Close every pooled handle; safe to call concurrently with the finalizer."""
    while True:
        try:
            connection = idle.pop()
        except IndexError:
            return
        connection.close()


@runtime_checkable
class RunStoreProtocol(Protocol):
    """Storage boundary decoupling runtime orchestration from SQLite specifics."""

    root: Path

    @property
    def closed(self) -> bool: ...

    def close(self) -> None: ...

    def connection(self) -> AbstractContextManager[sqlite3.Connection]: ...

    def cache_get(self, table: CacheTable, key: str) -> str | None: ...

    def cache_has(self, table: CacheTable, key: str) -> bool: ...

    def cache_put(self, table: CacheTable, key: str, value: str) -> None: ...

    def list_runs(
        self, *, limit: int = 50, offset: int = 0, scope: RunScope | None = None
    ) -> tuple[list[sqlite3.Row], int]: ...

    def collect_garbage(
        self, *, max_age_days: float, max_cache_bytes: int, dry_run: bool = False
    ) -> GarbageReport: ...


class RunStore:
    """Thread-safe SQLite access with pooled connections and ordered schema migrations."""

    def __init__(self, root: Path, *, max_idle_connections: int = MAX_IDLE_CONNECTIONS) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.database = root / "runs.db"
        self._max_idle = max_idle_connections
        self._lock = RLock()
        self._idle: list[sqlite3.Connection] = []
        self._closed = False
        # Closes pooled handles when an unclosed store is garbage collected.
        weakref.finalize(self, _close_connections, self._idle)
        self._migrate()

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Close idle connections; connections still checked out close on release."""
        with self._lock:
            self._closed = True
        _close_connections(self._idle)

    def _open(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database, timeout=30, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    def _migrate(self) -> None:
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

    def cache_get(self, table: CacheTable, key: str) -> str | None:
        """Read one cached payload and refresh its age at most once per day."""
        column = _CACHE_VALUE_COLUMNS[table]
        now = time.time()
        with self.connection() as connection:
            row = connection.execute(
                f"SELECT {column} AS value, last_used FROM {table} WHERE key=?", (key,)
            ).fetchone()
            if row is None:
                return None
            if now - row["last_used"] > CACHE_TOUCH_INTERVAL_SECONDS:
                connection.execute(f"UPDATE {table} SET last_used=? WHERE key=?", (now, key))
        return str(row["value"])

    def cache_has(self, table: CacheTable, key: str) -> bool:
        """Check for a cached payload without reading it."""
        with self.connection() as connection:
            row = connection.execute(f"SELECT 1 FROM {table} WHERE key=?", (key,)).fetchone()
        return row is not None

    def cache_put(self, table: CacheTable, key: str, value: str) -> None:
        column = _CACHE_VALUE_COLUMNS[table]
        with self.connection() as connection:
            connection.execute(
                f"""INSERT INTO {table} (key, {column}, last_used) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    {column}=excluded.{column}, last_used=excluded.last_used""",
                (key, value, time.time()),
            )

    def list_runs(
        self, *, limit: int = 50, offset: int = 0, scope: RunScope | None = None
    ) -> tuple[list[sqlite3.Row], int]:
        """Return lightweight run metadata rows ordered newest-first, plus total count.

        ``scope`` restricts both the rows and the count to the runs a caller may see.
        """
        bounded_limit = max(1, min(limit, 200))
        bounded_offset = max(0, offset)
        where, params = scope.sql("r") if scope is not None else ("1", ())
        with self.connection() as connection:
            total = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM runs r WHERE {where}", params
                ).fetchone()[0]
            )
            rows = connection.execute(
                f"""SELECT r.id, r.snapshot, r.status, r.processed, r.total, r.cache_hits,
                          r.error, r.timings, s.preview AS snapshot_preview
                FROM runs r
                LEFT JOIN snapshots s ON s.id = r.snapshot
                WHERE {where}
                ORDER BY r.created_at DESC, r.id DESC LIMIT ? OFFSET ?""",
                (*params, bounded_limit, bounded_offset),
            ).fetchall()
        return rows, total

    def run_visible(self, identity: str, scope: RunScope | None) -> bool:
        """Report whether a run exists and ``scope`` may see it."""
        where, params = scope.sql("r") if scope is not None else ("1", ())
        with self.connection() as connection:
            row = connection.execute(
                f"SELECT 1 FROM runs r WHERE r.id=? AND {where}", (identity, *params)
            ).fetchone()
        return row is not None

    def collect_garbage(
        self, *, max_age_days: float, max_cache_bytes: int, dry_run: bool = False
    ) -> GarbageReport:
        """Remove aged terminal runs, unreferenced snapshots, publications, and cold cache rows.

        Runs that are queued or running, and every snapshot they reference, are always kept.
        """
        report = GarbageReport(dry_run=dry_run)
        cutoff = time.time() - max_age_days * 24 * 60 * 60
        with self.connection() as connection:
            if not dry_run:
                connection.execute("BEGIN IMMEDIATE")
            runs = connection.execute(
                "SELECT id, snapshot, status, created_at FROM runs"
            ).fetchall()
            active_job_runs = {
                row["run_id"]
                for row in connection.execute(
                    "SELECT run_id FROM generation_jobs WHERE status IN ('queued', 'running')"
                )
            }
            expired = {
                row["id"]
                for row in runs
                if row["status"] in TERMINAL_STATUSES
                and row["created_at"] < cutoff
                and row["id"] not in active_job_runs
            }
            referenced = {row["snapshot"] for row in runs if row["id"] not in expired}
            old_snapshots = [
                row["id"]
                for row in connection.execute(
                    "SELECT id FROM snapshots WHERE created_at < ?", (cutoff,)
                )
                if row["id"] not in referenced
            ]
            cache_victims = self._cache_victims(connection, cutoff, max_cache_bytes)
            report.runs_deleted = len(expired)
            report.snapshots_deleted = len(old_snapshots)
            report.cache_rows_deleted = len(cache_victims)
            report.bytes_freed += sum(size for _table, _key, size in cache_victims)
            publications = [self.root / "publications" / run_id for run_id in sorted(expired)]
            report.publications_deleted = sum(path.is_dir() for path in publications)
            snapshot_dirs = [self.root / "snapshots" / snapshot_id for snapshot_id in old_snapshots]
            staging_dirs = self._stale_staging_dirs()
            report.staging_dirs_deleted = len(staging_dirs)
            report.bytes_freed += sum(
                _tree_size(path)
                for path in (*publications, *snapshot_dirs, *staging_dirs)
                if path.is_dir()
            )
            if dry_run:
                return report
            for run_id in expired:
                for table in (
                    "capacity_inputs",
                    "capacity_settings",
                    "target_evaluations",
                    "neutral_assessments",
                    "source_capacity_results",
                    "generation_jobs",
                ):
                    connection.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
                connection.execute("DELETE FROM runs WHERE id=?", (run_id,))
            for snapshot_id in old_snapshots:
                connection.execute("DELETE FROM snapshots WHERE id=?", (snapshot_id,))
            for table, key, _size in cache_victims:
                connection.execute(f"DELETE FROM {table} WHERE key=?", (key,))
        for path in (*publications, *snapshot_dirs, *staging_dirs):
            shutil.rmtree(path, ignore_errors=True)
        if expired or old_snapshots or cache_victims:
            self._compact()
        return report

    def _stale_staging_dirs(self) -> list[Path]:
        """Scratch directories abandoned by a crashed request, never live publications."""
        cutoff = time.time() - STALE_STAGING_SECONDS
        candidates = [
            path
            for path in self.root.iterdir()
            if path.name.startswith(STAGING_PREFIXES)
        ]
        publications = self.root / "publications"
        if publications.is_dir() and not publications.is_symlink():
            candidates.extend(publications.glob("*/.staging-*"))
        return sorted(
            path
            for path in candidates
            if path.is_dir()
            and not path.is_symlink()
            and not path.is_junction()
            and path.stat().st_mtime < cutoff
        )

    @staticmethod
    def _cache_victims(
        connection: sqlite3.Connection, cutoff: float, max_cache_bytes: int
    ) -> list[tuple[CacheTable, str, int]]:
        rows: list[tuple[float, CacheTable, str, int]] = []
        for table, column in _CACHE_VALUE_COLUMNS.items():
            rows.extend(
                (row["last_used"], table, row["key"], row["size"])
                for row in connection.execute(
                    f"SELECT key, LENGTH({column}) AS size, last_used FROM {table}"
                )
            )
        rows.sort(key=lambda item: item[0])
        total = sum(size for _used, _table, _key, size in rows)
        victims: list[tuple[CacheTable, str, int]] = []
        for used, table, key, size in rows:
            if used < cutoff or total > max_cache_bytes:
                victims.append((table, key, size))
                total -= size
        return victims

    def _compact(self) -> None:
        with closing(
            sqlite3.connect(self.database, timeout=30, isolation_level=None)
        ) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("VACUUM")


def _tree_size(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
