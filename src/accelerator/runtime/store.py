"""Run state persistence: derived results, caches, and retention over a state backend.

The backend is SQLite under the state directory (local, desktop, single server) or
PostgreSQL shared by API and worker replicas; see :mod:`accelerator.runtime.db`.
"""

from __future__ import annotations

import shutil
import time
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel

from accelerator.runtime.db import (
    StateBackend,
    StateConfig,
    StateConnection,
    WorkListener,
    open_state,
)
from accelerator.runtime.db.sqlite_schema import LATEST_SCHEMA_VERSION, LEGACY_OWNER, MIGRATIONS
from accelerator.runtime.principal import RunScope

__all__ = [
    "LATEST_SCHEMA_VERSION",
    "LEGACY_OWNER",
    "MIGRATIONS",
    "GarbageReport",
    "RunStore",
    "RunStoreProtocol",
]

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
# Serializes run and job admission (queue cap, job dedupe) with retention across replicas.
ADMISSION_LOCK = "admission"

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
    objects_deleted: int = 0
    object_cache_entries_deleted: int = 0
    bytes_freed: int = 0


@runtime_checkable
class RunStoreProtocol(Protocol):
    """Storage boundary decoupling runtime orchestration from the database backend."""

    root: Path

    @property
    def closed(self) -> bool: ...

    def close(self) -> None: ...

    def connection(self) -> AbstractContextManager[StateConnection]: ...

    def cache_get(self, table: CacheTable, key: str) -> str | None: ...

    def cache_has(self, table: CacheTable, key: str) -> bool: ...

    def cache_put(self, table: CacheTable, key: str, value: str) -> None: ...

    def list_runs(
        self, *, limit: int = 50, offset: int = 0, scope: RunScope | None = None
    ) -> tuple[list[Any], int]: ...

    def collect_garbage(
        self, *, max_age_days: float, max_cache_bytes: int, dry_run: bool = False
    ) -> GarbageReport: ...


class RunStore:
    """Run state over one backend: SQLite by default, PostgreSQL when ``state`` says so.

    ``database`` is the SQLite file path; PostgreSQL deployments never create it.
    """

    def __init__(
        self, root: Path, *, state: StateConfig | None = None, migrate: bool | None = None
    ) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.database = root / "runs.db"
        self.backend: StateBackend = open_state(state or StateConfig(), root, migrate=migrate)

    @property
    def closed(self) -> bool:
        return self.backend.closed

    def close(self) -> None:
        """Release pooled connections; connections still checked out close on release."""
        self.backend.close()

    def connection(self) -> AbstractContextManager[StateConnection]:
        """Yield a pooled connection inside a transaction that commits or rolls back."""
        return self.backend.connection()

    def lock(self, connection: StateConnection, name: str) -> None:
        """Serialize this transaction with every other writer taking lock ``name``."""
        self.backend.lock(connection, name)

    def begin_claim(self, connection: StateConnection) -> None:
        """Start a claim transaction; pair with ``claim_suffix`` on the claim query."""
        self.backend.begin_claim(connection)

    def notify_work(self, connection: StateConnection, kind: str) -> None:
        """Wake idle workers on other replicas once this transaction commits."""
        self.backend.notify(connection, kind)

    @property
    def claim_suffix(self) -> str:
        """Appended to claim queries so concurrent claimers skip each other's rows."""
        return self.backend.claim_suffix

    def exclusive(self, name: str) -> AbstractContextManager[bool]:
        """A fleet-wide try-lock: the block learns whether this process holds ``name``."""
        return self.backend.exclusive(name)

    def work_listener(self) -> WorkListener | None:
        return self.backend.listener()

    def schema_version(self) -> int:
        return self.backend.schema_version()

    def check_ready(self) -> None:
        """Raise unless the database answers and its schema is the one this build expects."""
        with self.connection() as connection:
            row = connection.execute(self.backend.schema_version_sql).fetchone()
        version = 0 if row is None else int(row[0])
        if version != LATEST_SCHEMA_VERSION:
            raise RuntimeError(
                f"State schema version {version} does not match {LATEST_SCHEMA_VERSION}"
            )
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
    ) -> tuple[list[Any], int]:
        """Return lightweight run metadata rows ordered newest-first, plus total count.

        ``scope`` restricts both the rows and the count to the runs a caller may see.
        """
        bounded_limit = max(1, min(limit, 200))
        bounded_offset = max(0, offset)
        where, params = scope.sql("r") if scope is not None else ("1=1", ())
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
        where, params = scope.sql("r") if scope is not None else ("1=1", ())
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
                # Admission takes the same lock, so no run can start using a snapshot that
                # this pass has already judged unreferenced.
                self.lock(connection, ADMISSION_LOCK)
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
                connection.execute(
                    """DELETE FROM snapshots WHERE id=?
                    AND NOT EXISTS (SELECT 1 FROM runs WHERE runs.snapshot = snapshots.id)""",
                    (snapshot_id,),
                )
            for table, key, _size in cache_victims:
                connection.execute(f"DELETE FROM {table} WHERE key=?", (key,))
        for path in (*publications, *snapshot_dirs, *staging_dirs):
            shutil.rmtree(path, ignore_errors=True)
        if expired or old_snapshots or cache_victims:
            self.backend.compact()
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
        connection: StateConnection, cutoff: float, max_cache_bytes: int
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


def _tree_size(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
