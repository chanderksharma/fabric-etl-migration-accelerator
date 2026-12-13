"""SQLite schema history for the run store.

Ordered, append-only: databases in the field are at any of these versions. Each step is
idempotent so a partially applied step can be retried, and a step that has shipped must
never change: add a new one instead, plus the equivalent step in ``postgres_schema``.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable

LATEST_SCHEMA_VERSION = 15
LEGACY_OWNER = "legacy"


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
    connection.execute("CREATE INDEX IF NOT EXISTS generation_jobs_run ON generation_jobs (run_id)")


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
