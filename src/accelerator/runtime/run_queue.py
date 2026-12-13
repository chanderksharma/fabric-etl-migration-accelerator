"""Durable run queue: admission, leased claims with epoch fencing, execution, cancellation.

A worker claims a run by bumping its ``epoch``; every later write is fenced on that epoch
and ``status='running'``, so a cancelled or reclaimed run cannot be committed by a stale
worker. Items run on the shared :class:`~accelerator.runtime.pool.ItemPool` under the item
and run time limits; the lease is renewed while the batch waits.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, wait
from pathlib import Path

from accelerator.runtime import metrics
from accelerator.runtime.assessment_service import (
    AssessmentOutcome,
    AssessmentService,
    neutral_estate,
)
from accelerator.runtime.db import DB_ERRORS
from accelerator.runtime.limits import ensure_free_space
from accelerator.runtime.models import Run, SnapshotPreview, WorkflowAssignment
from accelerator.runtime.principal import current_principal
from accelerator.runtime.run_context import RunContext
from accelerator.runtime.run_reader import RunReader
from accelerator.settings import bind_log_context, current_log_context
from etl_migration_core.contracts.ir import EtlPackage, SourcePlatform
from etl_migration_core.contracts.spi import TargetCapacityResult
from etl_migration_core.intake.discovery import InputRejectedError
from etl_migration_core.intake.domains import (
    load_business_domain_mapping,
    resolve_business_domain,
    resolve_workflow_value,
)
from etl_migration_core.intake.schemas import WorkflowCandidateResponse
from etl_migration_core.plugins import fault_detail
from etl_migration_core.sources.alteryx.graph import redact
from etl_portfolio_assessment.service.schemas import NeutralAssessmentResponse
from etl_target_fabric.assessment.schemas import (
    EstateAssessmentResponse,
    WorkflowAssessmentResponse,
)

LEASE_SECONDS = 300
LEASE_RENEWAL_INTERVAL_SECONDS = 60
WORKER_POLL_SECONDS = 5
MAX_RUN_ATTEMPTS = 5
# Written when a run completes. Assessment never runs a compiler, so its Fabric routing is
# the static support-matrix mapping until a stored Fabric evaluation confirms it.
STATIC_ASSESSMENT_BASIS = "static_mapping"

# Run lifecycle records keep the logger name operators already filter on.
logger = logging.getLogger("accelerator.runtime.runs")


def _timed_out_item(item: WorkflowCandidateResponse, limit: float) -> AssessmentOutcome:
    """Record an item that exceeded its time limit as one failed workflow.

    The worker thread cannot be stopped in-process and keeps running until the parser
    returns; its eventual result is discarded.
    """
    metrics.RUN_FAILURES.inc(reason="item_timeout")
    logger.warning("Workflow %s exceeded the %g-second item time limit", item.display_path, limit)
    message = (
        f"{item.display_path}: timed out after {limit:g} seconds "
        "(ACCELERATOR_ITEM_TIMEOUT_SECONDS)"
    )
    return [], message, 0, [], message, None


def _record_run_finished(status: str, started: float) -> None:
    metrics.RUNS_FINISHED.inc(status=status)
    metrics.RUN_DURATION.observe(time.perf_counter() - started, status=status)


def _validated_business_metadata(
    values: dict[str, str],
    known_keys: set[str],
    label: str,
) -> dict[str, str]:
    if unknown := sorted(set(values) - known_keys):
        raise ValueError(f"Unknown workflow assignment key: {unknown[0]}")
    validated: dict[str, str] = {}
    for key, raw_value in values.items():
        value = raw_value.strip()
        if not value:
            continue
        if len(value) > 256:
            raise ValueError(f"{label.title()} exceeds 256 characters")
        validated[key] = value
    return validated


class RunQueue:
    """Queue, claim, execute, and cancel assessment runs."""

    def __init__(
        self,
        context: RunContext,
        reader: RunReader,
        assessments: AssessmentService,
        parse_item: Callable[[WorkflowCandidateResponse], EtlPackage],
    ) -> None:
        self._context = context
        self._reader = reader
        self._assessments = assessments
        self._parse_item = parse_item

    def queue_depth(self) -> dict[str, dict[str, int]]:
        """Count queued and running runs and generation jobs."""
        return self._context.repository.queue_depth()

    def preview(self, source: Path) -> SnapshotPreview:
        """Stage an immutable snapshot of ``source`` for review before a run is queued."""
        ensure_free_space(
            self._context.root, self._context.min_free_bytes, operation="stage a snapshot"
        )
        try:
            return self._context.snapshots.preview(source, load_business_domain_mapping(source))
        except InputRejectedError as error:
            logger.warning("Discovery rejected the input: %s", error.reason)
            raise

    def assignment_items(self, snapshot_id: str) -> list[WorkflowAssignment]:
        """Return editable business metadata rows for a confirmed snapshot."""
        preview = self._reader.snapshot(snapshot_id, verify_files=False)
        assignments: list[WorkflowAssignment] = []
        for item in preview.workflows:
            if item.source_platform is SourcePlatform.ALTERYX:
                assignments.append(
                    WorkflowAssignment(
                        key=item.display_path,
                        display_path=item.display_path,
                        business_domain=resolve_business_domain(
                            item.display_path,
                            item.display_path,
                            "Unassigned",
                            preview.business_domains,
                        ),
                    )
                )
                continue
            package = self._parse_item(item)
            for asset in package.assets:
                asset_path = "/".join(part for part in (asset.folder, asset.name) if part)
                display_path = (
                    f"{item.display_path}!{asset_path}" if asset_path else item.display_path
                )
                source_domain = str(asset.metadata.get("business_domain") or "Unassigned")
                source_owner = str(asset.metadata.get("business_owner") or "Unassigned")
                assignments.append(
                    WorkflowAssignment(
                        key=asset.native_id,
                        display_path=display_path,
                        business_domain=resolve_business_domain(
                            display_path,
                            asset.native_id,
                            source_domain,
                            preview.business_domains,
                        ),
                        business_owner=source_owner,
                    )
                )
        return assignments

    def create_run(
        self,
        snapshot_id: str,
        business_domains: dict[str, str] | None = None,
        business_owners: dict[str, str] | None = None,
    ) -> Run:
        preview = self._reader.snapshot(snapshot_id)
        if not preview.workflows:
            raise ValueError("No supported workflows were found; select a different input")
        if business_domains or business_owners:
            known_keys = {item.key for item in self.assignment_items(snapshot_id)}
            domains = _validated_business_metadata(
                business_domains or {}, known_keys, "business domain"
            )
            owners = _validated_business_metadata(
                business_owners or {}, known_keys, "business owner"
            )
        else:
            domains = {}
            owners = {}
        identity = uuid.uuid4().hex
        self._context.repository.insert_run(
            identity,
            snapshot_id,
            preview.workflow_count,
            domains,
            owners,
            current_principal(),
            max_queued=self._context.max_queued,
        )
        logger.info("Run %s queued: %d workflows", identity, preview.workflow_count)
        self._context.audit.record(
            "run.create",
            run_id=identity,
            details={"snapshot_id": snapshot_id, "workflow_count": preview.workflow_count},
        )
        return self._reader.get_run(identity)

    def pending(self) -> list[str]:
        return self._context.repository.pending_runs()

    def claim(self, identity: str) -> int | None:
        return self._context.repository.claim_run(
            identity, max_attempts=MAX_RUN_ATTEMPTS, lease_seconds=LEASE_SECONDS
        )

    def claim_next(self, limit: int) -> list[tuple[str, int]]:
        """Claim up to ``limit`` of the oldest queued or expired runs for this worker."""
        return self._context.repository.claim_next_runs(
            limit, max_attempts=MAX_RUN_ATTEMPTS, lease_seconds=LEASE_SECONDS
        )

    def release(self, identity: str, epoch: int) -> bool:
        return self._context.repository.release_run(identity, epoch)

    def execute(self, identity: str) -> None:
        """Assess a claimed run, binding its ID to every log record written while it runs."""
        with bind_log_context(run_id=identity):
            epoch = self.claim(identity)
            if epoch is None:
                return
            self._execute_claimed(identity, epoch)

    def execute_claimed(self, identity: str, epoch: int) -> None:
        """Assess a run this worker already claimed under ``epoch``."""
        with bind_log_context(run_id=identity):
            self._execute_claimed(identity, epoch)

    def _execute_claimed(self, identity: str, epoch: int) -> None:
        repository = self._context.repository
        started = time.perf_counter()
        run = self._reader.get_run(identity, include_result=False)
        logger.info("Run %s started: %d workflows", identity, run.total)
        pending: dict[Future[AssessmentOutcome], int] = {}

        def abandon() -> None:
            # Queued items are dropped; an item already running cannot be interrupted and
            # finishes in the background with its result ignored.
            for future in pending:
                future.cancel()
            pending.clear()

        try:
            snapshot = self._reader.snapshot(run.snapshot_id)
            if repository.run_lease(identity, epoch) is None:
                return
            verified = time.perf_counter()
            outcomes = self._assess_items(identity, epoch, snapshot, pending, abandon, started)
            if outcomes is None:
                return
            self._commit(identity, epoch, run, snapshot, outcomes, started, verified)
        except Exception as error:
            expected = isinstance(error, (OSError, ValueError, KeyError, *DB_ERRORS))
            if not expected:
                logger.exception("Run %s failed unexpectedly", identity)
            message = redact(str(error) if expected else f"Unexpected {fault_detail(error)}")
            if repository.fail_run(identity, epoch, message):
                _record_run_finished("failed", started)
                metrics.RUN_FAILURES.inc(reason="error" if expected else "unexpected")
                logger.warning("Run %s failed: %s", identity, message)
        finally:
            abandon()

    def _assess_items(
        self,
        identity: str,
        epoch: int,
        snapshot: SnapshotPreview,
        pending: dict[Future[AssessmentOutcome], int],
        abandon: Callable[[], None],
        started: float,
    ) -> dict[int, AssessmentOutcome] | None:
        """Schedule items on the shared pool, renewing the lease; None once the run stops."""
        repository = self._context.repository
        items = self._context.items
        run_limit = self._context.run_timeout_seconds
        run_deadline = time.monotonic() + run_limit if run_limit > 0 else None
        item_limit = self._context.item_timeout_seconds
        work = iter(enumerate(snapshot.workflows))
        item_started: dict[int, float] = {}
        outcomes: dict[int, AssessmentOutcome] = {}
        hits = 0
        context = current_log_context()

        def assess(index: int, item: WorkflowCandidateResponse) -> AssessmentOutcome:
            item_started[index] = time.monotonic()
            with bind_log_context(**context):
                return self._assessments.assess_item_with_neutral(item)

        def fill_slots() -> None:
            while len(pending) < items.size:
                try:
                    index, item = next(work)
                except StopIteration:
                    break
                pending[items.submit(assess, index, item)] = index

        fill_slots()
        while pending:
            now = time.monotonic()
            if run_deadline is not None and now >= run_deadline:
                abandon()
                self._fail_timed_out_run(identity, epoch, started)
                return None
            timeout = float(WORKER_POLL_SECONDS)
            if run_deadline is not None:
                timeout = min(timeout, run_deadline - now)
            if item_limit > 0:
                for index in pending.values():
                    if index in item_started:
                        timeout = min(timeout, item_started[index] + item_limit - now)
            completed, _ = wait(pending, timeout=max(timeout, 0.01), return_when=FIRST_COMPLETED)
            now = time.monotonic()
            expired = [
                future
                for future, index in pending.items()
                if future not in completed
                and item_limit > 0
                and index in item_started
                and now - item_started[index] >= item_limit
            ]
            lease = repository.run_lease(identity, epoch)
            if lease is None:
                abandon()
                logger.info("Run %s stopped: cancelled or claimed by another worker", identity)
                return None
            if completed or expired:
                for future in completed:
                    index = pending.pop(future)
                    outcome = future.result()
                    outcomes[index] = outcome
                    hits += outcome[2]
                for future in expired:
                    index = pending.pop(future)
                    future.cancel()
                    outcomes[index] = _timed_out_item(snapshot.workflows[index], item_limit)
                lease_updated = repository.record_run_progress(
                    identity, epoch, len(outcomes), hits, LEASE_SECONDS
                )
            elif lease <= time.time() + LEASE_RENEWAL_INTERVAL_SECONDS:
                lease_updated = repository.renew_run_lease(identity, epoch, LEASE_SECONDS)
            else:
                lease_updated = True
            if not lease_updated:
                abandon()
                return None
            fill_slots()
        return outcomes

    def _commit(
        self,
        identity: str,
        epoch: int,
        run: Run,
        snapshot: SnapshotPreview,
        outcomes: dict[int, AssessmentOutcome],
        started: float,
        verified: float,
    ) -> None:
        """Merge item outcomes in snapshot order and commit them under the claim epoch."""
        assessments: list[WorkflowAssessmentResponse] = []
        failures: list[str] = []
        neutral_assessments: list[NeutralAssessmentResponse] = []
        neutral_failures: list[str] = []
        source_capacity: list[tuple[str, str, TargetCapacityResult]] = []
        hits = 0
        for index in sorted(outcomes):
            item_assessments, failure, hit, item_neutral, neutral_failure, capacity = outcomes[
                index
            ]
            hits += hit
            assessments.extend(item_assessments)
            if failure is not None:
                failures.append(failure)
            neutral_assessments.extend(item_neutral)
            if neutral_failure is not None:
                neutral_failures.append(neutral_failure)
            if capacity is not None:
                source_item = snapshot.workflows[index]
                source_capacity.append(
                    (source_item.display_path, source_item.adapter_id, capacity)
                )
        domain_mappings = {**snapshot.business_domains, **run.business_domains}
        assessments = [
            assessment.model_copy(
                update={
                    "business_domain": resolve_business_domain(
                        assessment.path,
                        assessment.native_id,
                        assessment.business_domain,
                        domain_mappings,
                    ),
                    "business_owner": resolve_workflow_value(
                        assessment.path,
                        assessment.native_id,
                        assessment.business_owner,
                        run.business_owners,
                    ),
                }
            )
            for assessment in assessments
        ]
        neutral_assessments = [
            assessment.model_copy(
                update={
                    "business_domain": resolve_business_domain(
                        assessment.path,
                        assessment.native_id,
                        assessment.business_domain,
                        domain_mappings,
                    )
                }
            )
            for assessment in neutral_assessments
        ]
        assessed = time.perf_counter()
        result = EstateAssessmentResponse(
            workflow_count=len(assessments),
            failed_count=len(failures),
            assessments=assessments,
            failures=failures,
            workflows=snapshot.workflows,
            skipped=snapshot.skipped,
        )
        neutral_result = neutral_estate(snapshot, neutral_assessments, neutral_failures)
        result_json = result.model_dump_json()
        neutral_json = neutral_result.model_dump_json()
        persisted = time.perf_counter()
        timings = {
            "verify_ms": round((verified - started) * 1000, 1),
            "assess_ms": round((assessed - verified) * 1000, 1),
            "persist_ms": round((persisted - assessed) * 1000, 1),
            "total_ms": round((persisted - started) * 1000, 1),
        }
        committed = self._context.repository.complete_run(
            identity,
            epoch,
            result_json=result_json,
            timings=timings,
            basis=STATIC_ASSESSMENT_BASIS,
            neutral_json=neutral_json,
            source_capacity=source_capacity,
        )
        if not committed:
            logger.info("Run %s finished after it was cancelled or reclaimed", identity)
            return
        _record_run_finished("completed", started)
        if failures:
            metrics.RUN_FAILURES.inc(len(failures), reason="workflow")
        logger.info(
            "Run %s completed: %d assessments, %d failures, %d cache hits, %s",
            identity,
            len(assessments),
            len(failures),
            hits,
            ", ".join(f"{name}={value:g}" for name, value in timings.items()),
        )

    def _fail_timed_out_run(self, identity: str, epoch: int, started: float) -> None:
        """Stop a run at its time limit without waiting for items still in flight."""
        limit = self._context.run_timeout_seconds
        message = (
            f"Run exceeded its {limit:g}-second time limit "
            "(ACCELERATOR_RUN_TIMEOUT_SECONDS); split the input or raise the limit"
        )
        if self._context.repository.fail_run(identity, epoch, message):
            _record_run_finished("failed", started)
            metrics.RUN_FAILURES.inc(reason="run_timeout")
            logger.warning("Run %s timed out after %g seconds", identity, limit)

    def cancel(self, identity: str, *, include_result: bool = True) -> Run:
        """Cancel a queued or running run; the worker stops scheduling its items."""
        self._reader.read_run(identity, include_result=False)
        if self._context.repository.cancel_run(identity):
            metrics.RUNS_FINISHED.inc(status="cancelled")
            logger.info("Run %s cancelled", identity)
            self._context.audit.record("run.cancel", run_id=identity)
        return self._reader.get_run(identity, include_result=include_result)
