"""Fabric candidate generation, the content-keyed candidate cache, and generation jobs."""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from collections.abc import Callable

from pydantic import TypeAdapter, ValidationError

from accelerator.runtime import metrics
from accelerator.runtime.artifacts import project_candidate
from accelerator.runtime.assessment_service import ParsedWorkflowCache
from accelerator.runtime.db import DB_ERRORS
from accelerator.runtime.identity import candidate_cache_key
from accelerator.runtime.models import GenerationJob, SnapshotPreview
from accelerator.runtime.run_context import RunContext
from accelerator.runtime.run_queue import LEASE_SECONDS, MAX_RUN_ATTEMPTS
from accelerator.runtime.run_reader import RunReader
from accelerator.settings import bind_log_context
from etl_migration_core.contracts.ir import IR_VERSION, EtlAsset, EtlPackage, SourcePlatform
from etl_migration_core.intake.schemas import WorkflowCandidateResponse
from etl_migration_core.plugins import fault_detail
from etl_migration_core.sources.alteryx import AlteryxSourceAdapter
from etl_migration_core.sources.alteryx.graph import WorkflowGraph, WorkflowParseError, redact
from etl_migration_core.sources.base import SourceCodeGenerationAdapter
from etl_target_fabric.assessment.ir_assessment import ASSESSMENT_RULES_VERSION, REGISTRY_VERSIONS
from etl_target_fabric.compilers.alteryx import Candidate, Target, generate_candidate
from etl_target_fabric.compilers.ir import ETL_COMPILER_VERSION, EtlCompiledCandidate, compile_asset

ALL_TARGETS: tuple[Target, ...] = ("dataflow", "notebook", "pipeline")
_CANDIDATES = TypeAdapter(list[Candidate])
_NOT_ASSESSED = "Complete an assessment before generating candidates"

# Run lifecycle records keep the logger name operators already filter on.
logger = logging.getLogger("accelerator.runtime.runs")


class LeaseLostError(Exception):
    """The generation job lease was claimed by another worker."""


def blocked_generation_candidate(
    item: WorkflowCandidateResponse, target: Target, message: str
) -> Candidate:
    platform = item.source_platform
    return Candidate(
        workflow=item.display_path,
        target=target,
        validation_state="blocked",
        translation_mode="scaffold",
        source_sha256=item.sha256,
        code_sha256=hashlib.sha256(message.encode()).hexdigest(),
        diagnostics=[message],
        source_platform=(
            platform if isinstance(platform, SourcePlatform) else SourcePlatform.ALTERYX
        ),
    )


def informatica_candidate(
    display_path: str,
    package: EtlPackage,
    asset: EtlAsset,
    target: Target,
    *,
    compiled: EtlCompiledCandidate | None = None,
) -> Candidate:
    if not isinstance(package.source_platform, SourcePlatform):
        raise ValueError(f"Fabric generation does not support source {package.source_platform!r}")
    compiled_result = compiled or compile_asset(package, asset, target)
    asset_path = "/".join(part for part in (asset.folder, asset.name) if part)
    workflow = f"{display_path}!{asset_path}" if asset_path else display_path
    code = compiled_result.code
    return Candidate(
        workflow=workflow,
        target=target,
        validation_state=compiled_result.validation_state,
        translation_mode=(
            "native" if compiled_result.validation_state == "generated_unvalidated" else "scaffold"
        ),
        deployable=compiled_result.deployable,
        definition_ready=compiled_result.deployable,
        runtime_ready=compiled_result.runtime_ready,
        source_sha256=package.source_sha256 or hashlib.sha256(display_path.encode()).hexdigest(),
        code_sha256=hashlib.sha256(code.encode()).hexdigest(),
        graph_version=IR_VERSION,
        registry_version=REGISTRY_VERSIONS[package.source_platform],
        rules_version=ASSESSMENT_RULES_VERSION,
        compiler_version=ETL_COMPILER_VERSION,
        code=code,
        diagnostics=list(compiled_result.diagnostics),
        required_bindings=list(compiled_result.required_bindings),
        definition_queries=list(compiled_result.definition_queries),
        loaded_queries=list(compiled_result.loaded_outputs),
        source_platform=package.source_platform,
        source_product=package.source_product,
        asset_type=asset.asset_type,
        native_id=asset.native_id,
        folder=asset.folder,
    )


class GenerationService:
    """Compile candidates per workflow, cache them by content, and run generation jobs."""

    def __init__(
        self, context: RunContext, reader: RunReader, parsed: ParsedWorkflowCache
    ) -> None:
        self._context = context
        self._reader = reader
        self._parsed = parsed

    def ensure_supported(self, snapshot: SnapshotPreview) -> None:
        for item in snapshot.workflows:
            if isinstance(item.source_platform, SourcePlatform):
                continue
            adapter = self._context.source_registry.get(item.adapter_id)
            if (
                not isinstance(adapter, SourceCodeGenerationAdapter)
                or not adapter.supports_code_generation()
            ):
                raise ValueError(
                    f"Source adapter {item.adapter_id!r} supports assessment "
                    "but not Fabric code generation"
                )

    def supports_generation(self, identity: str) -> bool:
        """Return whether every source adapter in a completed run opts into codegen."""
        run = self._reader.get_run(identity, include_result=False)
        if run.status != "completed":
            return False
        try:
            self.ensure_supported(self._reader.snapshot(run.snapshot_id))
        except ValueError:
            return False
        return True

    def generate(self, identity: str, target: Target) -> list[Candidate]:
        run = self._reader.completed_run(identity, _NOT_ASSESSED)
        return self.generate_targets(self._reader.snapshot(run.snapshot_id), (target,))[target]

    def generate_targets(
        self,
        snapshot: SnapshotPreview,
        targets: tuple[Target, ...],
        renew: Callable[[], bool] | None = None,
    ) -> dict[Target, list[Candidate]]:
        """Parse each workflow once and compile every requested target from that parse.

        One workflow's unexpected fault becomes a blocked candidate. Disk, database,
        and ValueError contract failures still abort the estate: a partial write is
        not a successful one, and an unsupported source is a caller-visible rejection.
        """
        self.ensure_supported(snapshot)
        generated: dict[Target, list[Candidate]] = {target: [] for target in targets}
        for item in snapshot.workflows:
            if renew is not None and not renew():
                raise LeaseLostError()
            local: dict[Target, list[Candidate]] = {target: [] for target in targets}
            try:
                self._generate_item(item, targets, local)
            except (OSError, ValueError, LeaseLostError):
                raise
            except DB_ERRORS:
                raise
            except Exception as error:  # one workflow must not abort the estate
                message = (
                    f"unexpected generation fault: {item.display_path}: "
                    f"{redact(fault_detail(error))}"
                )
                logger.error(
                    "Unexpected generation fault for %s", item.display_path, exc_info=error
                )
                for target in targets:
                    generated[target].append(blocked_generation_candidate(item, target, message))
                continue
            for target in targets:
                generated[target].extend(local[target])
        return generated

    def _generate_item(
        self,
        item: WorkflowCandidateResponse,
        targets: tuple[Target, ...],
        generated: dict[Target, list[Candidate]],
    ) -> None:
        if item.source_platform is SourcePlatform.ALTERYX:
            self._generate_alteryx_item(item, targets, generated)
            return
        package = self._parsed.parse(item)
        for asset in package.assets:
            for target in targets:
                generated[target].append(
                    self._cached_informatica_candidate(item, package, asset, target)
                )

    def _generate_alteryx_item(
        self,
        item: WorkflowCandidateResponse,
        targets: tuple[Target, ...],
        generated: dict[Target, list[Candidate]],
    ) -> None:
        path = self._context.snapshots.local_path(item)
        pending: list[tuple[Target, str]] = []
        for target in targets:
            key = candidate_cache_key(
                source_sha256=item.sha256,
                display_path=item.display_path,
                platform=str(item.source_platform),
                target=target,
                asset_id=item.display_path,
            )
            cached = self._read_cached_candidate(key)
            if cached is not None:
                generated[target].append(cached)
            else:
                pending.append((target, key))
        if not pending:
            return
        try:
            graph: WorkflowGraph | None = AlteryxSourceAdapter().legacy_graph(path)
        except WorkflowParseError:
            graph = None
        for target, key in pending:
            candidate = generate_candidate(path, target, graph=graph).model_copy(
                update={"workflow": item.display_path}
            )
            self._store_cached_candidate(key, candidate)
            generated[target].append(candidate)

    def _cached_informatica_candidate(
        self,
        item: WorkflowCandidateResponse,
        package: EtlPackage,
        asset: EtlAsset,
        target: Target,
    ) -> Candidate:
        key = candidate_cache_key(
            source_sha256=item.sha256,
            display_path=item.display_path,
            platform=str(item.source_platform),
            target=target,
            asset_id=asset.native_id,
        )
        cached = self._read_cached_candidate(key)
        if cached is not None:
            return cached
        candidate = informatica_candidate(item.display_path, package, asset, target)
        self._store_cached_candidate(key, candidate)
        return candidate

    def _read_cached_candidate(self, key: str) -> Candidate | None:
        cached = self._context.repository.cache_get("cache", key)
        if cached is None:
            return None
        try:
            return Candidate.model_validate_json(cached)
        except ValidationError:
            return None

    def _store_cached_candidate(self, key: str, candidate: Candidate) -> None:
        repository = self._context.repository
        repository.cache_put("cache", key, candidate.model_dump_json())
        repository.cache_put(
            "cache",
            "artifact:" + key,
            project_candidate(candidate).model_dump_json(),
        )

    def workflow_candidates(
        self, identity: str, workflow_index: int, target: Target
    ) -> list[Candidate]:
        """Return one workflow's candidates from the cache, verifying only that file."""
        run = self._reader.completed_run(identity, _NOT_ASSESSED)
        snapshot = self._reader.snapshot(run.snapshot_id, verify_files=False)
        if not 0 <= workflow_index < len(snapshot.workflows):
            raise KeyError("Workflow index not found")
        selected = snapshot.workflows[workflow_index]
        self._context.snapshots.verify_item(selected)
        narrowed = snapshot.model_copy(update={"workflows": [selected]})
        return self.generate_targets(narrowed, (target,))[target]

    # Generation jobs

    def create_generation_job(self, identity: str, target: Target) -> GenerationJob:
        """Queue generation, or return the job already queued or running for this target.

        The synchronous generate and preview routes stay unchanged.
        """
        self._reader.completed_run(identity, _NOT_ASSESSED)
        job_id = uuid.uuid4().hex
        existing = self._context.repository.queue_generation_job(
            job_id, identity, target, max_queued=self._context.max_queued
        )
        if existing is not None:
            return existing
        logger.info("Generation job %s queued for run %s target %s", job_id, identity, target)
        self._context.audit.record(
            "generation_job.create",
            run_id=identity,
            details={"job_id": job_id, "target": target},
        )
        return GenerationJob(id=job_id, run_id=identity, target=target, status="queued")

    def cancel_generation_job(self, identity: str, job_id: str) -> GenerationJob:
        """Cancel a queued or running job; a running job stops at its next workflow."""
        self._reader.read_run(identity, include_result=False)
        cancelled, job = self._context.repository.cancel_generation_job(identity, job_id)
        if job is None:
            raise KeyError("Generation job not found")
        if cancelled:
            metrics.GENERATION_JOBS_FINISHED.inc(status="cancelled")
            logger.info("Generation job %s for run %s cancelled", job_id, identity)
            self._context.audit.record(
                "generation_job.cancel",
                run_id=identity,
                details={"job_id": job_id, "target": job.target},
            )
        return job

    def generation_jobs(self, identity: str) -> list[GenerationJob]:
        self._reader.get_run(identity, include_result=False)
        return self._context.repository.generation_jobs(identity)

    def pending_generation_jobs(self) -> list[str]:
        return self._context.repository.pending_generation_jobs()

    def execute_generation_job(self, job_id: str) -> None:
        """Compute and cache candidates. This must not call the artifact writer."""
        with bind_log_context(job_id=job_id):
            claimed = self._context.repository.claim_generation_job(
                job_id, max_attempts=MAX_RUN_ATTEMPTS, lease_seconds=LEASE_SECONDS
            )
            if claimed is None:
                return
            run_id, target, epoch = claimed
            with bind_log_context(run_id=run_id):
                self._execute_generation_job(job_id, run_id, target, epoch)

    def claim_next_generation_jobs(self, limit: int) -> list[tuple[str, str, Target, int]]:
        """Claim up to ``limit`` of the oldest claimable jobs for this worker."""
        return self._context.repository.claim_next_generation_jobs(
            limit, max_attempts=MAX_RUN_ATTEMPTS, lease_seconds=LEASE_SECONDS
        )

    def execute_claimed_generation_job(
        self, job_id: str, run_id: str, target: Target, epoch: int
    ) -> None:
        """Run a job this worker already claimed under ``epoch``."""
        with bind_log_context(job_id=job_id, run_id=run_id):
            self._execute_generation_job(job_id, run_id, target, epoch)

    def _execute_generation_job(
        self, job_id: str, run_id: str, target: Target, epoch: int
    ) -> None:
        repository = self._context.repository
        limit = self._context.run_timeout_seconds
        started = time.perf_counter()
        deadline = time.monotonic() + limit if limit > 0 else None

        def renew() -> bool:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Generation job exceeded its {limit:g}-second time "
                    "limit (ACCELERATOR_RUN_TIMEOUT_SECONDS)"
                )
            return repository.renew_generation_lease(job_id, epoch, LEASE_SECONDS)

        logger.info("Generation job %s started for run %s target %s", job_id, run_id, target)
        try:
            run = self._reader.completed_run(run_id, _NOT_ASSESSED)
            snapshot = self._reader.snapshot(run.snapshot_id)
            generated = self.generate_targets(snapshot, (target,), renew=renew)
            if not repository.renew_generation_lease(job_id, epoch, LEASE_SECONDS):
                raise LeaseLostError()
            payload = _CANDIDATES.dump_json(generated[target]).decode()
            if repository.complete_generation_job(job_id, epoch, payload):
                metrics.GENERATION_JOBS_FINISHED.inc(status="completed")
                logger.info(
                    "Generation job %s completed: %d candidates in %.0f ms",
                    job_id,
                    len(generated[target]),
                    (time.perf_counter() - started) * 1000,
                )
        except LeaseLostError:
            logger.info("Generation job %s stopped: cancelled or claimed by another worker", job_id)
            return
        except Exception as error:
            expected = isinstance(error, (OSError, ValueError, KeyError, *DB_ERRORS))
            if not expected:
                logger.exception("Generation job %s failed unexpectedly", job_id)
            message = redact(str(error) if expected else f"Unexpected {fault_detail(error)}")
            if repository.fail_generation_job(job_id, epoch, message):
                metrics.GENERATION_JOBS_FINISHED.inc(status="failed")
                metrics.RUN_FAILURES.inc(
                    reason="job_timeout" if isinstance(error, TimeoutError) else "job_error"
                )
                logger.warning("Generation job %s failed: %s", job_id, message)
