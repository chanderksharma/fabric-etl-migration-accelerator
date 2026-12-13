"""``RunService``: the stable facade over the run services that share one ``RunContext``.

Persistence lives in ``repository``; behaviour in ``run_reader``, ``run_queue``,
``assessment_service``, ``generation_service``, ``artifact_service``, ``capacity``,
``pricing_config``, ``feature_flag_service``, and ``exports``. Keep this module delegation only.
"""

from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import BinaryIO, Self

from accelerator.runtime.artifact_service import ArtifactService
from accelerator.runtime.artifacts import artifact_path as _artifact_path
from accelerator.runtime.assessment_service import AssessmentService, ParsedWorkflowCache
from accelerator.runtime.audit import AuditEventPage, AuditLog
from accelerator.runtime.capacity import CapacityService
from accelerator.runtime.db import StateConfig, StateConnection, WorkListener
from accelerator.runtime.exports import assessment_csv
from accelerator.runtime.feature_flag_service import FeatureFlagService
from accelerator.runtime.features import FeatureFlags
from accelerator.runtime.generation_service import GenerationService
from accelerator.runtime.models import (
    ArtifactPublication,
    ClaimedWork,
    GenerationJob,
    Run,
    RunStatus,
    RunTargetEvaluation,
    SnapshotPreview,
    WorkflowAssignment,
)
from accelerator.runtime.objects import ObjectStore, object_store_from_settings
from accelerator.runtime.objects.gc import collect_object_garbage
from accelerator.runtime.pricing_config import PricingConfigService
from accelerator.runtime.publications import PublicationService
from accelerator.runtime.run_context import RunContext
from accelerator.runtime.run_queue import MAX_RUN_ATTEMPTS, RunQueue
from accelerator.runtime.run_reader import RunReader
from accelerator.runtime.store import GarbageReport
from accelerator.runtime.targets import TargetOrchestrator
from accelerator.settings import (
    DEFAULT_ITEM_TIMEOUT_SECONDS,
    DEFAULT_MAX_PARALLEL_ITEMS,
    DEFAULT_MAX_QUEUED,
    DEFAULT_MIN_FREE_BYTES,
    DEFAULT_RUN_TIMEOUT_SECONDS,
    Settings,
)
from etl_migration_core.contracts.spi import (
    PricingDiscountProfile,
    SourceFabricDesign,
    TargetCapacityResult,
    TargetGenerationResult,
)
from etl_migration_core.pricing import PricingProviderRegistry
from etl_migration_core.sources.defaults import create_default_registry
from etl_migration_core.sources.registry import SourceAdapterRegistry
from etl_migration_core.targets.registry import TargetPlatformRegistry
from etl_portfolio_assessment.evidence.extractor import EvidenceResponse
from etl_portfolio_assessment.service.schemas import NeutralEstateAssessmentResponse
from etl_target_fabric.capacity.model import CapacityPortfolioEstimate, CapacityUpdate
from etl_target_fabric.compilers.alteryx import Candidate, Target
from etl_target_fabric.delivery.artifact_writer import ArtifactWriteResult

__all__ = [
    "MAX_RUN_ATTEMPTS", "ArtifactWriteResult", "Run", "RunService", "RunStatus",
    "RunTargetEvaluation", "SnapshotPreview", "_artifact_path",
]


def _context_attribute(name: str) -> property:
    """Expose one shared setting as a read/write attribute every service observes."""

    def read(service: "RunService") -> object:
        return getattr(service._context, name)

    def write(service: "RunService", value: object) -> None:
        setattr(service._context, name, value)

    return property(read, write)


class RunService:
    """Single-host WAL store with atomic work claims and commit fencing."""

    root: Path = _context_attribute("root")  # type: ignore[assignment]
    artifact_root: Path = _context_attribute("artifact_root")  # type: ignore[assignment]
    # A time limit of 0 disables it.
    item_timeout_seconds: float = _context_attribute("item_timeout_seconds")  # type: ignore[assignment]
    run_timeout_seconds: float = _context_attribute("run_timeout_seconds")  # type: ignore[assignment]
    max_queued: int = _context_attribute("max_queued")  # type: ignore[assignment]
    min_free_bytes: int = _context_attribute("min_free_bytes")  # type: ignore[assignment]

    def __init__(
        self,
        root: Path,
        artifact_root: Path | None = None,
        source_registry: SourceAdapterRegistry | None = None,
        pricing_registry: PricingProviderRegistry | None = None,
        *,
        item_timeout_seconds: float = DEFAULT_ITEM_TIMEOUT_SECONDS,
        run_timeout_seconds: float = DEFAULT_RUN_TIMEOUT_SECONDS,
        max_parallel_items: int = DEFAULT_MAX_PARALLEL_ITEMS,
        max_queued: int = DEFAULT_MAX_QUEUED,
        min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
        state: StateConfig | None = None,
        objects: ObjectStore | None = None,
        object_cache_dir: Path | None = None,
    ) -> None:
        self._context = context = RunContext.create(
            root, artifact_root, source_registry, pricing_registry,
            item_timeout_seconds=item_timeout_seconds, run_timeout_seconds=run_timeout_seconds,
            max_parallel_items=max_parallel_items, max_queued=max_queued,
            min_free_bytes=min_free_bytes, state=state, objects=objects,
            object_cache_dir=object_cache_dir,
        )
        self._store = context.store
        self.database = context.store.database
        self._source_registry = context.source_registry
        self._items = context.items
        self._parsed = ParsedWorkflowCache(context)
        self._targets = TargetOrchestrator(self._store, self._parsed.parse, pool=self._items)
        self._reader = RunReader(context, self._targets)
        self._flags = FeatureFlagService(context.repository, context.audit)
        self._pricing = PricingConfigService(
            context.repository, context.pricing_registry, context.audit, self._flags
        )
        self._capacity = CapacityService(context, self._reader, self._parsed.parse, self._pricing)
        self._assessments = AssessmentService(context, self._reader, self._parsed, self._pricing)
        self._queue = RunQueue(context, self._reader, self._assessments, self._parsed.parse)
        self._generation = GenerationService(context, self._reader, self._parsed)
        self._artifacts = ArtifactService(
            context,
            self._reader,
            self._generation,
            PublicationService(root, context.objects.publications if context.objects else None),
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """Build the service the way every entry point should: one settings object."""
        return cls(
            settings.state_dir,
            artifact_root=settings.artifact_dir,
            source_registry=create_default_registry(plugin_allowlist=settings.plugin_allowlist),
            item_timeout_seconds=settings.item_timeout_seconds,
            run_timeout_seconds=settings.run_timeout_seconds,
            max_parallel_items=settings.max_parallel_items,
            max_queued=settings.max_queued,
            min_free_bytes=settings.min_free_bytes,
            state=StateConfig.from_settings(settings),
            objects=object_store_from_settings(settings),
        )

    @property
    def audit(self) -> AuditLog:
        """Append-only record of state-changing actions stored beside the runs."""
        return self._context.audit

    def audit_events(self, *, limit: int = 100, offset: int = 0) -> AuditEventPage:
        return self._context.audit.page(limit=limit, offset=offset)

    @property
    def object_store(self) -> ObjectStore | None:
        """The shared snapshot and publication store; ``None`` when files stay local."""
        return self._context.objects.store if self._context.objects else None

    def check_objects_ready(self) -> None:
        """Raise unless the shared object store (when configured) is reachable."""
        if self._context.objects is not None:
            self._context.objects.store.check()

    @property
    def closed(self) -> bool:
        return self._store.closed

    @property
    def source_registry(self) -> SourceAdapterRegistry:
        """Return the active source adapter registry."""
        return self._source_registry

    @property
    def pricing_registry(self) -> PricingProviderRegistry:
        """Return the active pricing provider registry."""
        return self._context.pricing_registry

    def _connection(self) -> AbstractContextManager[StateConnection]:
        return self._store.connection()

    @property
    def state_backend(self) -> str:
        return self._store.backend.name

    def check_ready(self) -> None:
        """Raise unless the state database answers at the expected schema version."""
        self._store.check_ready()

    def exclusive(self, name: str) -> AbstractContextManager[bool]:
        """Fleet-wide try-lock (PostgreSQL advisory lock); always held on SQLite."""
        return self._store.exclusive(name)

    def work_listener(self) -> WorkListener | None:
        """Cross-replica queued-work notifications; ``None`` where polling is all there is."""
        return self._store.work_listener()

    def __enter__(self) -> Self:
        if self.closed:
            raise ValueError("Run store is closed")
        return self

    def __exit__(self, *_error: object) -> None:
        self.close()

    def close(self) -> None:
        self._items.shutdown()
        self._store.close()

    def collect_garbage(
        self, *, max_age_days: float = 30, max_cache_bytes: int = 512 * 1024 * 1024, dry_run: bool
    ) -> GarbageReport:
        """Apply the retention policy; ``artifact_root`` holds per-workflow output, untouched."""
        report = self._context.repository.collect_garbage(
            max_age_days=max_age_days, max_cache_bytes=max_cache_bytes, dry_run=dry_run
        )
        if self._context.objects is None:
            return report
        return collect_object_garbage(
            self._context.objects, self._store.connection, report, dry_run=dry_run
        )

    def feature_flags(self) -> FeatureFlags:
        return self._flags.feature_flags()

    def update_feature_flags(self, flags: FeatureFlags) -> FeatureFlags:
        return self._flags.update_feature_flags(flags)

    def default_org_pricing_profile(self) -> PricingDiscountProfile:
        return self._pricing.default_org_pricing_profile()

    def has_custom_org_pricing(self) -> bool:
        return self._pricing.has_custom_org_pricing()

    def org_pricing_profile(self) -> PricingDiscountProfile:
        return self._pricing.org_pricing_profile()

    def update_org_pricing_profile(self, profile: PricingDiscountProfile) -> PricingDiscountProfile:
        return self._pricing.update_org_pricing_profile(profile)

    def reset_org_pricing_profile(self) -> PricingDiscountProfile:
        return self._pricing.reset_org_pricing_profile()

    def active_pricing_profile(self) -> PricingDiscountProfile:
        return self._pricing.active_pricing_profile()

    def preview(self, source: Path) -> SnapshotPreview:
        return self._queue.preview(source)

    def snapshot_preview(self, snapshot_id: str) -> SnapshotPreview:
        return self._reader.snapshot(snapshot_id, verify_files=False)

    def assignment_items(self, snapshot_id: str) -> list[WorkflowAssignment]:
        return self._queue.assignment_items(snapshot_id)

    def create_run(
        self,
        snapshot_id: str,
        business_domains: dict[str, str] | None = None,
        business_owners: dict[str, str] | None = None,
    ) -> Run:
        return self._queue.create_run(snapshot_id, business_domains, business_owners)

    def queue_depth(self) -> dict[str, dict[str, int]]:
        return self._queue.queue_depth()

    def pending(self) -> list[str]:
        return self._queue.pending()

    def execute(self, identity: str) -> None:
        self._queue.execute(identity)

    def claim_work(self, limit: int) -> list[ClaimedWork]:
        """Claim up to ``limit`` runs, then generation jobs, oldest first, for this worker."""
        if limit <= 0:
            return []
        work = [
            ClaimedWork("run", identity, epoch, identity)
            for identity, epoch in self._queue.claim_next(limit)
        ]
        if len(work) < limit:
            work.extend(
                ClaimedWork("generation_job", job_id, epoch, run_id, target)
                for job_id, run_id, target, epoch in self._generation.claim_next_generation_jobs(
                    limit - len(work)
                )
            )
        return work

    def execute_claimed(self, work: ClaimedWork) -> None:
        if work.kind == "run":
            self._queue.execute_claimed(work.identity, work.epoch)
        elif work.target is not None:
            self._generation.execute_claimed_generation_job(
                work.identity, work.run_id, work.target, work.epoch
            )

    def release_claimed(self, work: ClaimedWork) -> bool:
        """Expire a claim now so another worker can take it (graceful shutdown)."""
        if work.kind == "run":
            return self._queue.release(work.identity, work.epoch)
        return self._context.repository.release_generation_job(work.identity, work.epoch)

    def cancel(self, identity: str, *, include_result: bool = True) -> Run:
        return self._queue.cancel(identity, include_result=include_result)

    def run_visible(self, identity: str) -> bool:
        return self._reader.run_visible(identity)

    def get_run(self, identity: str, *, include_result: bool = True) -> Run:
        return self._reader.get_run(identity, include_result=include_result)

    def get_run_status(self, identity: str) -> RunStatus:
        return self._reader.get_run_status(identity)

    def list_runs(self, *, limit: int = 50, offset: int = 0) -> tuple[list[RunStatus], int]:
        return self._reader.list_runs(limit=limit, offset=offset)

    def ensure_fabric_fit(self, identity: str) -> Run:
        return self._reader.ensure_fabric_fit(identity)

    def assess_neutral(self, identity: str) -> NeutralEstateAssessmentResponse:
        return self._assessments.assess_neutral(identity)

    def get_neutral_assessment(self, identity: str) -> NeutralEstateAssessmentResponse:
        return self._assessments.get_neutral_assessment(identity)

    def supports_technical_details(self, identity: str) -> bool:
        return self._assessments.supports_technical_details(identity)

    def source_fabric_design(self, identity: str, workflow_index: int) -> SourceFabricDesign | None:
        return self._assessments.source_fabric_design(identity, workflow_index)

    def evidence(self, identity: str, workflow_index: int | None = None) -> EvidenceResponse:
        return self._assessments.evidence(identity, workflow_index)

    def export_csv(self, identity: str) -> str:
        return assessment_csv(
            self.get_run(identity), include_effort=self.feature_flags().estimated_person_days
        )

    def get_capacity(self, identity: str, business_domain: str = "") -> CapacityPortfolioEstimate:
        return self._capacity.get_capacity(identity, business_domain)

    def get_source_capacity(
        self, identity: str, business_domain: str = ""
    ) -> list[TargetCapacityResult]:
        return self._capacity.get_source_capacity(identity, business_domain)

    def update_capacity(
        self, identity: str, update: CapacityUpdate, business_domain: str = ""
    ) -> CapacityPortfolioEstimate:
        return self._capacity.update_capacity(identity, update, business_domain)

    def export_capacity_csv(self, identity: str) -> str:
        return self._capacity.export_capacity_csv(identity)

    def evaluate_target(
        self, identity: str, platform_id: str, registry: TargetPlatformRegistry
    ) -> list[RunTargetEvaluation]:
        return self._reader.evaluate_target(identity, platform_id, registry)

    def get_target_evaluations(self, identity: str, platform_id: str) -> list[RunTargetEvaluation]:
        return self._reader.get_target_evaluations(identity, platform_id)

    def generate_for_target(
        self, identity: str, platform_id: str, target_kind: str, registry: TargetPlatformRegistry
    ) -> list[TargetGenerationResult]:
        """Generate target-neutral artifact previews via TargetCodeGeneratorProvider."""
        run = self._reader.completed_run(
            identity, "Complete an assessment before generating target previews"
        )
        snapshot = self._reader.snapshot(run.snapshot_id)
        self._generation.ensure_supported(snapshot)
        return self._targets.generate_for_target(snapshot, platform_id, target_kind, registry)

    def estimate_target_capacity(
        self, identity: str, platform_id: str, registry: TargetPlatformRegistry
    ) -> list[TargetCapacityResult]:
        return self._reader.estimate_target_capacity(identity, platform_id, registry)

    def supports_generation(self, identity: str) -> bool:
        return self._generation.supports_generation(identity)

    def generate(self, identity: str, target: Target) -> list[Candidate]:
        return self._generation.generate(identity, target)

    def workflow_candidates(
        self, identity: str, workflow_index: int, target: Target
    ) -> list[Candidate]:
        return self._generation.workflow_candidates(identity, workflow_index, target)

    def create_generation_job(self, identity: str, target: Target) -> GenerationJob:
        return self._generation.create_generation_job(identity, target)

    def cancel_generation_job(self, identity: str, job_id: str) -> GenerationJob:
        return self._generation.cancel_generation_job(identity, job_id)

    def generation_jobs(self, identity: str) -> list[GenerationJob]:
        return self._generation.generation_jobs(identity)

    def pending_generation_jobs(self) -> list[str]:
        return self._generation.pending_generation_jobs()

    def execute_generation_job(self, job_id: str) -> None:
        self._generation.execute_generation_job(job_id)

    def candidate_package(self, identity: str, target: Target) -> bytes:
        return self._artifacts.candidate_package(identity, target)

    def preview_candidates(self, identity: str, target: Target) -> list[Candidate]:
        return self._artifacts.preview_candidates(identity, target)

    def workflow_package(self, identity: str, workflow: str) -> tuple[bytes, str]:
        return self._artifacts.workflow_package(identity, workflow)

    def write_artifacts(
        self, identity: str, target: Target, *, write_plan: bool = True
    ) -> ArtifactWriteResult:
        return self._artifacts.write_artifacts(identity, target, write_plan=write_plan)

    def write_all_artifacts(self, identity: str) -> dict[Target, ArtifactWriteResult]:
        return self._artifacts.write_all_artifacts(identity)

    def write_selected_artifacts(
        self,
        identity: str,
        targets_by_workflow: Mapping[str, Sequence[Target]],
        *,
        write_plan: bool = True,
        clean_unselected_targets: bool = False,
    ) -> ArtifactWriteResult:
        return self._artifacts.write_selected_artifacts(
            identity,
            targets_by_workflow,
            write_plan=write_plan,
            clean_unselected_targets=clean_unselected_targets,
        )

    @contextmanager
    def stage_all_artifacts(self, identity: str) -> Iterator[dict[Target, ArtifactWriteResult]]:
        with self._artifacts.stage_all_artifacts(identity) as staged:
            yield staged

    def publish_artifacts(self, identity: str) -> ArtifactPublication:
        return self._artifacts.publish_artifacts(identity)

    def verify_publication(self, identity: str, digest: str) -> ArtifactPublication:
        return self._artifacts.verify_publication(identity, digest)

    def verify_staged_publication(self, identity: str, digest: str, staged_root: Path) -> str:
        return self._artifacts.verify_staged_publication(identity, digest, staged_root)

    def publication_package(self, identity: str, digest: str) -> bytes:
        """Package only verified publication manifest entries in a deterministic ZIP."""
        with self.open_publication_package(identity, digest) as package:
            return package.read()

    def open_publication_package(self, identity: str, digest: str) -> BinaryIO:
        return self._artifacts.open_publication_package(identity, digest)
