"""SQL for runs, generation jobs, neutral baselines, and run-scoped configuration.

Every statement the run services issue lives here, on top of the pooled connections and
schema migrations of :class:`~accelerator.runtime.store.RunStore`, in the SQL dialect both
state backends accept. Fenced writes compare the claim ``epoch`` and ``status`` so a worker
that lost its lease cannot commit. Claims lock their rows (``claim_suffix``), so concurrent
workers on any number of replicas never claim the same run or job.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager
from typing import Any, Literal

from pydantic import TypeAdapter

from accelerator.runtime import metrics
from accelerator.runtime.db import StateConnection
from accelerator.runtime.limits import QueueFullError
from accelerator.runtime.models import GenerationJob, Run, RunStatus
from accelerator.runtime.principal import Principal, RunScope
from accelerator.runtime.store import ADMISSION_LOCK, CacheTable, GarbageReport, RunStore
from etl_migration_core.contracts.spi import TargetCapacityResult
from etl_target_fabric.assessment.schemas import EstateAssessmentResponse
from etl_target_fabric.compilers.alteryx import Candidate, Target

# Run lifecycle records keep the logger name operators already filter on.
logger = logging.getLogger("accelerator.runtime.runs")

_JOB_COLUMNS = "id, run_id, target, status, attempts, error, result"
_CLAIMABLE = "(status='queued' OR (status='running' AND lease<?))"
_GENERATION_TARGETS = frozenset({"notebook", "dataflow", "pipeline"})
_CANDIDATES = TypeAdapter(list[Candidate])
ClaimTable = Literal["runs", "generation_jobs"]
_ASSESSMENT_TYPE_BY_PLATFORM: dict[str, str] = {
    "alteryx": "Alteryx",
    "informatica_powercenter": "Informatica",
    "informatica_idmc": "Informatica",
    "databricks": "Databricks",
}


def _assessment_type_label(platform: str | None, product: str | None = None) -> str | None:
    normalized = (platform or "").strip().casefold()
    if normalized in _ASSESSMENT_TYPE_BY_PLATFORM:
        return _ASSESSMENT_TYPE_BY_PLATFORM[normalized]
    clean_product = (product or "").strip()
    if clean_product:
        return clean_product
    if normalized:
        return normalized.replace("_", " ").title()
    return None


def derive_assessment_type(
    snapshot_preview_json: str | None,
    result: EstateAssessmentResponse | None = None,
) -> str | None:
    """Label a run by its source families, from the snapshot or else the stored result."""
    labels: set[str] = set()
    if snapshot_preview_json:
        try:
            payload = json.loads(snapshot_preview_json)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            workflows = payload.get("workflows")
            if isinstance(workflows, list):
                for item in workflows:
                    if not isinstance(item, dict):
                        continue
                    label = _assessment_type_label(
                        str(item.get("source_platform") or ""),
                        str(item.get("source_product") or ""),
                    )
                    if label:
                        labels.add(label)
    if not labels and result is not None:
        for assessment in result.assessments:
            label = _assessment_type_label(
                str(assessment.source_platform),
                assessment.source_product,
            )
            if label:
                labels.add(label)
    return ", ".join(sorted(labels, key=str.casefold)) if labels else None


def generation_job(row: Any) -> GenerationJob:
    payload = row["result"]
    return GenerationJob(
        id=row["id"],
        run_id=row["run_id"],
        target=row["target"],
        status=row["status"],
        attempts=row["attempts"],
        error=row["error"],
        candidates=_CANDIDATES.validate_json(payload) if payload else None,
    )


class RunRepository:
    """Persistence for the run services; callers never write SQL themselves."""

    def __init__(self, store: RunStore) -> None:
        self.store = store

    def connection(self) -> AbstractContextManager[StateConnection]:
        return self.store.connection()

    def cache_get(self, table: CacheTable, key: str) -> str | None:
        return self.store.cache_get(table, key)

    def cache_has(self, table: CacheTable, key: str) -> bool:
        return self.store.cache_has(table, key)

    def cache_put(self, table: CacheTable, key: str, value: str) -> None:
        self.store.cache_put(table, key, value)

    def collect_garbage(
        self, *, max_age_days: float, max_cache_bytes: int, dry_run: bool
    ) -> GarbageReport:
        """Apply the retention policy to runs, snapshots, publications, caches, and scratch."""
        report = self.store.collect_garbage(
            max_age_days=max_age_days, max_cache_bytes=max_cache_bytes, dry_run=dry_run
        )
        logger.info(
            "Retention pass%s: %d runs, %d snapshots, %d publications, %d cache rows, "
            "%d stale staging dirs, %d bytes",
            " (dry run)" if dry_run else "",
            report.runs_deleted,
            report.snapshots_deleted,
            report.publications_deleted,
            report.cache_rows_deleted,
            report.staging_dirs_deleted,
            report.bytes_freed,
        )
        return report

    # Admission

    def queue_depth(self) -> dict[str, dict[str, int]]:
        """Count queued and running runs and generation jobs."""
        depth: dict[str, dict[str, int]] = {
            "run": {"queued": 0, "running": 0},
            "generation_job": {"queued": 0, "running": 0},
        }
        with self.connection() as connection:
            for kind, table in (("run", "runs"), ("generation_job", "generation_jobs")):
                for row in connection.execute(
                    f"""SELECT status, COUNT(*) AS total FROM {table}
                    WHERE status IN ('queued', 'running') GROUP BY status"""
                ):
                    depth[kind][row["status"]] = int(row["total"])
        return depth

    @staticmethod
    def _require_queue_capacity(
        connection: StateConnection, kind: str, max_queued: int
    ) -> None:
        """Refuse new work once queued plus running runs and jobs reach ``max_queued``.

        Callers hold the admission lock, so the count cannot go stale before their insert.
        """
        active = sum(
            int(
                connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE status IN ('queued', 'running')"
                ).fetchone()[0]
            )
            for table in ("runs", "generation_jobs")
        )
        if active >= max_queued:
            metrics.REJECTED_SUBMISSIONS.inc(reason="queue_full", operation=kind)
            logger.warning(
                "Refusing new %s: %d queued or running, limit %d", kind, active, max_queued
            )
            raise QueueFullError(
                f"{active} runs and jobs are already queued or running; "
                "wait for some to finish and try again"
            )

    # Runs

    def insert_run(
        self,
        identity: str,
        snapshot_id: str,
        total: int,
        domains: Mapping[str, str],
        owners: Mapping[str, str],
        principal: Principal | None,
        *,
        max_queued: int,
    ) -> None:
        with self.connection() as connection:
            self.store.lock(connection, ADMISSION_LOCK)
            self._require_queue_capacity(connection, "run", max_queued)
            connection.execute(
                """INSERT INTO runs
                (id,snapshot,status,total,created_at,business_domains,business_owners,
                 owner_subject,tenant_id)
                VALUES (?,?,'queued',?,?,?,?,?,?)""",
                (
                    identity,
                    snapshot_id,
                    total,
                    time.time(),
                    json.dumps(dict(domains), sort_keys=True),
                    json.dumps(dict(owners), sort_keys=True),
                    principal.subject if principal is not None else None,
                    principal.tenant if principal is not None else None,
                ),
            )
            self.store.notify_work(connection, "run")

    def read_run(
        self, identity: str, *, include_result: bool, scope: RunScope | None
    ) -> tuple[Run, str | None]:
        """Read one run as stored, with the routing basis recorded when it completed.

        A run outside ``scope`` reads exactly like a missing one.
        """
        scope_sql, scope_params = scope.sql("r") if scope is not None else ("1=1", ())
        columns = (
            "r.id, r.snapshot, r.status, r.processed, r.total, r.cache_hits, r.error, "
            "r.timings, r.assessment_basis, r.business_domains, r.business_owners, "
            + ("r.result, " if include_result else "")
            + "s.preview AS snapshot_preview"
        )
        with self.connection() as connection:
            row = connection.execute(
                f"SELECT {columns} FROM runs r "
                f"LEFT JOIN snapshots s ON s.id = r.snapshot WHERE r.id=? AND {scope_sql}",
                (identity, *scope_params),
            ).fetchone()
        if row is None:
            raise KeyError("Run not found")
        parsed_result = (
            EstateAssessmentResponse.model_validate_json(row["result"])
            if include_result and row["result"]
            else None
        )
        run = Run(
            id=row["id"],
            snapshot_id=row["snapshot"],
            status=row["status"],
            processed=row["processed"],
            total=row["total"],
            cache_hits=row["cache_hits"],
            assessment_type=derive_assessment_type(row["snapshot_preview"], parsed_result),
            error=row["error"],
            timings=json.loads(row["timings"]) if row["timings"] else None,
            business_domains=json.loads(row["business_domains"] or "{}"),
            business_owners=json.loads(row["business_owners"] or "{}"),
            result=parsed_result,
        )
        return run, row["assessment_basis"]

    def list_runs(
        self, *, limit: int, offset: int, scope: RunScope | None
    ) -> tuple[list[RunStatus], int]:
        rows, total = self.store.list_runs(limit=limit, offset=offset, scope=scope)
        runs = [
            RunStatus(
                id=row["id"],
                snapshot_id=row["snapshot"],
                status=row["status"],
                processed=row["processed"],
                total=row["total"],
                cache_hits=row["cache_hits"],
                assessment_type=derive_assessment_type(dict(row).get("snapshot_preview")),
                error=row["error"],
                timings=json.loads(row["timings"]) if row["timings"] else None,
            )
            for row in rows
        ]
        return runs, total

    def run_visible(self, identity: str, scope: RunScope | None) -> bool:
        return self.store.run_visible(identity, scope)

    def pending_runs(self) -> list[str]:
        with self.connection() as connection:
            return [
                row["id"]
                for row in connection.execute(
                    "SELECT id FROM runs WHERE status='queued' OR (status='running' AND lease<?)",
                    (time.time(),),
                )
            ]

    def _claim(
        self,
        connection: StateConnection,
        table: ClaimTable,
        *,
        identity: str | None,
        limit: int,
        max_attempts: int,
        lease_seconds: float,
    ) -> list[tuple[Any, int]]:
        """Claim one row by ID, or the oldest ``limit`` claimable rows, bumping each epoch.

        Rows another transaction is claiming are skipped, never waited on. A row already
        interrupted ``max_attempts`` times is failed instead of claimed.
        """
        self.store.begin_claim(connection)
        now = time.time()
        columns = "id, attempts" + (", run_id, target" if table == "generation_jobs" else "")
        if identity is not None:
            rows = connection.execute(
                f"SELECT {columns} FROM {table} WHERE id=? AND {_CLAIMABLE}"
                f"{self.store.claim_suffix}",
                (identity, now),
            ).fetchall()
        else:
            rows = connection.execute(
                f"SELECT {columns} FROM {table} WHERE {_CLAIMABLE} "
                f"ORDER BY created_at, id LIMIT ?{self.store.claim_suffix}",
                (now, max(1, limit)),
            ).fetchall()
        claimed: list[tuple[Any, int]] = []
        for row in rows:
            if row["attempts"] >= max_attempts:
                if table == "runs":
                    logger.error("Run %s abandoned after %s attempts", row["id"], max_attempts)
                    message = (
                        f"Run abandoned after {max_attempts} interrupted attempts; "
                        "a workflow may be crashing the process. Remove it and start a new run."
                    )
                else:
                    message = (
                        f"Generation job abandoned after {max_attempts} interrupted attempts"
                    )
                connection.execute(
                    f"UPDATE {table} SET status='failed', error=?, lease=0 WHERE id=?",
                    (message, row["id"]),
                )
                continue
            connection.execute(
                f"""UPDATE {table}
                SET status='running', epoch=epoch+1, attempts=attempts+1, lease=?
                WHERE id=?""",
                (now + lease_seconds, row["id"]),
            )
            epoch = connection.execute(
                f"SELECT epoch FROM {table} WHERE id=?", (row["id"],)
            ).fetchone()["epoch"]
            claimed.append((row, int(epoch)))
        return claimed

    def claim_run(self, identity: str, *, max_attempts: int, lease_seconds: float) -> int | None:
        """Atomically claim a queued or expired run and return its new fencing epoch."""
        with self.connection() as connection:
            claimed = self._claim(
                connection,
                "runs",
                identity=identity,
                limit=1,
                max_attempts=max_attempts,
                lease_seconds=lease_seconds,
            )
        return claimed[0][1] if claimed else None

    def claim_next_runs(
        self, limit: int, *, max_attempts: int, lease_seconds: float
    ) -> list[tuple[str, int]]:
        """Claim up to ``limit`` of the oldest claimable runs as ``(run_id, epoch)`` pairs."""
        with self.connection() as connection:
            claimed = self._claim(
                connection,
                "runs",
                identity=None,
                limit=limit,
                max_attempts=max_attempts,
                lease_seconds=lease_seconds,
            )
        return [(str(row["id"]), epoch) for row, epoch in claimed]

    def release_run(self, identity: str, epoch: int) -> bool:
        """Give up a claim now (graceful shutdown) so another worker reclaims it at once.

        The run stays ``running`` with an expired lease; the next claim bumps the epoch,
        which fences out any late write from this worker.
        """
        with self.connection() as connection:
            return bool(
                connection.execute(
                    "UPDATE runs SET lease=0 WHERE id=? AND epoch=? AND status='running'",
                    (identity, epoch),
                ).rowcount
            )

    def run_lease(self, identity: str, epoch: int) -> float | None:
        """Return the lease of a run this worker still holds, or None once it is lost."""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT lease FROM runs WHERE id=? AND epoch=? AND status='running'",
                (identity, epoch),
            ).fetchone()
        return None if row is None else float(row["lease"])

    def record_run_progress(
        self, identity: str, epoch: int, processed: int, hits: int, lease_seconds: float
    ) -> bool:
        with self.connection() as connection:
            return bool(
                connection.execute(
                    """UPDATE runs SET processed=?, cache_hits=?, lease=?
                    WHERE id=? AND epoch=? AND status='running'""",
                    (processed, hits, time.time() + lease_seconds, identity, epoch),
                ).rowcount
            )

    def renew_run_lease(self, identity: str, epoch: int, lease_seconds: float) -> bool:
        with self.connection() as connection:
            return bool(
                connection.execute(
                    """UPDATE runs SET lease=?
                    WHERE id=? AND epoch=? AND status='running'""",
                    (time.time() + lease_seconds, identity, epoch),
                ).rowcount
            )

    def complete_run(
        self,
        identity: str,
        epoch: int,
        *,
        result_json: str,
        timings: Mapping[str, float],
        basis: str,
        neutral_json: str,
        source_capacity: Iterable[tuple[str, str, TargetCapacityResult]],
    ) -> bool:
        """Commit a run result with its neutral baseline and source capacity, fenced."""
        with self.connection() as connection:
            updated = connection.execute(
                """UPDATE runs SET status='completed', result=?, timings=?,
                assessment_basis=?, lease=0
                WHERE id=? AND epoch=? AND status='running'""",
                (result_json, json.dumps(dict(timings)), basis, identity, epoch),
            ).rowcount
            if updated:
                self._save_neutral(connection, identity, neutral_json)
                connection.execute(
                    "DELETE FROM source_capacity_results WHERE run_id=?", (identity,)
                )
                connection.executemany(
                    """INSERT INTO source_capacity_results
                    (run_id, source_path, adapter_id, result_json)
                    VALUES (?, ?, ?, ?)""",
                    [
                        (identity, source_path, adapter_id, estimate.model_dump_json())
                        for source_path, adapter_id, estimate in source_capacity
                    ],
                )
        return bool(updated)

    def fail_run(self, identity: str, epoch: int, message: str) -> bool:
        with self.connection() as connection:
            return bool(
                connection.execute(
                    """UPDATE runs SET status='failed', error=?, lease=0
                    WHERE id=? AND epoch=? AND status='running'""",
                    (message, identity, epoch),
                ).rowcount
            )

    def cancel_run(self, identity: str) -> bool:
        with self.connection() as connection:
            return bool(
                connection.execute(
                    """UPDATE runs SET status='cancelled',epoch=epoch+1,lease=0
                    WHERE id=? AND status IN ('queued','running')""",
                    (identity,),
                ).rowcount
            )

    # Neutral baselines and source capacity

    @staticmethod
    def _save_neutral(connection: StateConnection, identity: str, payload: str) -> None:
        connection.execute(
            """INSERT INTO neutral_assessments (run_id, assessment_json) VALUES (?, ?)
            ON CONFLICT(run_id) DO UPDATE SET assessment_json=excluded.assessment_json""",
            (identity, payload),
        )

    def save_neutral_assessment(self, identity: str, payload: str) -> None:
        with self.connection() as connection:
            self._save_neutral(connection, identity, payload)

    def neutral_assessment(self, identity: str) -> str | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT assessment_json FROM neutral_assessments WHERE run_id=?", (identity,)
            ).fetchone()
        return None if row is None else str(row["assessment_json"])

    def source_capacity_results(self, identity: str) -> list[TargetCapacityResult]:
        with self.connection() as connection:
            rows = connection.execute(
                """SELECT result_json FROM source_capacity_results
                WHERE run_id=? ORDER BY source_path, adapter_id""",
                (identity,),
            ).fetchall()
        return [TargetCapacityResult.model_validate_json(row["result_json"]) for row in rows]

    # Generation jobs

    def queue_generation_job(
        self, job_id: str, identity: str, target: Target, *, max_queued: int
    ) -> GenerationJob | None:
        """Insert a job, or return the job already queued or running for this target."""
        with self.connection() as connection:
            self.store.lock(connection, ADMISSION_LOCK)
            existing = connection.execute(
                f"""SELECT {_JOB_COLUMNS} FROM generation_jobs
                WHERE run_id=? AND target=? AND status IN ('queued', 'running')""",
                (identity, target),
            ).fetchone()
            if existing is not None:
                return generation_job(existing)
            self._require_queue_capacity(connection, "generation_job", max_queued)
            connection.execute(
                """INSERT INTO generation_jobs
                (id, run_id, target, status, created_at) VALUES (?, ?, ?, 'queued', ?)""",
                (job_id, identity, target, time.time()),
            )
            self.store.notify_work(connection, "generation_job")
        return None

    def cancel_generation_job(
        self, identity: str, job_id: str
    ) -> tuple[bool, GenerationJob | None]:
        with self.connection() as connection:
            cancelled = connection.execute(
                """UPDATE generation_jobs SET status='cancelled', epoch=epoch+1, lease=0
                WHERE id=? AND run_id=? AND status IN ('queued', 'running')""",
                (job_id, identity),
            ).rowcount
            row = connection.execute(
                f"SELECT {_JOB_COLUMNS} FROM generation_jobs WHERE id=? AND run_id=?",
                (job_id, identity),
            ).fetchone()
        return bool(cancelled), (None if row is None else generation_job(row))

    def generation_jobs(self, identity: str) -> list[GenerationJob]:
        with self.connection() as connection:
            rows = connection.execute(
                f"""SELECT {_JOB_COLUMNS}
                FROM generation_jobs WHERE run_id=? ORDER BY created_at, id""",
                (identity,),
            ).fetchall()
        return [generation_job(row) for row in rows]

    def pending_generation_jobs(self) -> list[str]:
        with self.connection() as connection:
            return [
                row["id"]
                for row in connection.execute(
                    """SELECT id FROM generation_jobs
                    WHERE status='queued' OR (status='running' AND lease<?)""",
                    (time.time(),),
                )
            ]

    def claim_generation_job(
        self, job_id: str, *, max_attempts: int, lease_seconds: float
    ) -> tuple[str, Target, int] | None:
        with self.connection() as connection:
            claimed = self._claim(
                connection,
                "generation_jobs",
                identity=job_id,
                limit=1,
                max_attempts=max_attempts,
                lease_seconds=lease_seconds,
            )
            if not claimed:
                return None
            row, epoch = claimed[0]
            target = row["target"]
            if target not in _GENERATION_TARGETS:
                raise ValueError(f"Unsupported generation target {target!r}")
            return row["run_id"], target, epoch

    def claim_next_generation_jobs(
        self, limit: int, *, max_attempts: int, lease_seconds: float
    ) -> list[tuple[str, str, Target, int]]:
        """Claim up to ``limit`` of the oldest claimable jobs as ``(job, run, target, epoch)``."""
        with self.connection() as connection:
            claimed = self._claim(
                connection,
                "generation_jobs",
                identity=None,
                limit=limit,
                max_attempts=max_attempts,
                lease_seconds=lease_seconds,
            )
            jobs: list[tuple[str, str, Target, int]] = []
            for row, epoch in claimed:
                target = row["target"]
                if target not in _GENERATION_TARGETS:
                    # One malformed row must not roll back, and so block, the whole batch.
                    connection.execute(
                        "UPDATE generation_jobs SET status='failed', error=?, lease=0 WHERE id=?",
                        (f"Unsupported generation target {target!r}", row["id"]),
                    )
                    continue
                jobs.append((str(row["id"]), str(row["run_id"]), target, epoch))
        return jobs

    def release_generation_job(self, job_id: str, epoch: int) -> bool:
        """Give up a job claim now; the next claim bumps the epoch and fences this worker."""
        with self.connection() as connection:
            return bool(
                connection.execute(
                    """UPDATE generation_jobs SET lease=0
                    WHERE id=? AND epoch=? AND status='running'""",
                    (job_id, epoch),
                ).rowcount
            )

    def renew_generation_lease(self, job_id: str, epoch: int, lease_seconds: float) -> bool:
        with self.connection() as connection:
            return bool(
                connection.execute(
                    """UPDATE generation_jobs SET lease=?
                    WHERE id=? AND epoch=? AND status='running'""",
                    (time.time() + lease_seconds, job_id, epoch),
                ).rowcount
            )

    def complete_generation_job(self, job_id: str, epoch: int, payload: str) -> bool:
        with self.connection() as connection:
            return bool(
                connection.execute(
                    """UPDATE generation_jobs SET status='completed', result=?, error=NULL, lease=0
                    WHERE id=? AND epoch=? AND status='running'""",
                    (payload, job_id, epoch),
                ).rowcount
            )

    def fail_generation_job(self, job_id: str, epoch: int, message: str) -> bool:
        with self.connection() as connection:
            return bool(
                connection.execute(
                    """UPDATE generation_jobs SET status='failed', error=?, lease=0
                    WHERE id=? AND epoch=? AND status='running'""",
                    (message, job_id, epoch),
                ).rowcount
            )

    # Administrator configuration

    def org_pricing_json(self) -> str | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT value_json FROM pricing_config WHERE key='org_profile'"
            ).fetchone()
        return None if row is None else str(row["value_json"])

    def save_org_pricing(self, payload: str) -> None:
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO pricing_config (key, value_json) VALUES ('org_profile', ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json""",
                (payload,),
            )

    def delete_org_pricing(self) -> None:
        with self.connection() as connection:
            connection.execute("DELETE FROM pricing_config WHERE key='org_profile'")

    def feature_flag_values(self) -> dict[str, bool]:
        with self.connection() as connection:
            rows = connection.execute("SELECT key, enabled FROM feature_flags").fetchall()
        return {str(row["key"]): bool(row["enabled"]) for row in rows}

    def save_feature_flags(self, values: Mapping[str, bool]) -> None:
        with self.connection() as connection:
            connection.executemany(
                """INSERT INTO feature_flags (key, enabled) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET enabled=excluded.enabled""",
                [(key, int(enabled)) for key, enabled in values.items()],
            )
