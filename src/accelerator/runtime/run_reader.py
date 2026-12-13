"""Scoped run reads, snapshot access, and Fabric routing confirmation."""

from __future__ import annotations

from accelerator.runtime.models import (
    Run,
    RunStatus,
    RunTargetEvaluation,
    SnapshotPreview,
)
from accelerator.runtime.principal import RunScope, current_principal
from accelerator.runtime.run_context import RunContext
from accelerator.runtime.targets import FABRIC_PLATFORM_ID, TargetOrchestrator
from etl_migration_core.contracts.spi import TargetCapacityResult
from etl_migration_core.targets.registry import TargetPlatformRegistry
from etl_target_fabric.provider import FabricTargetProvider


class RunReader:
    """Every run read applies the ownership scope of the caller bound to the request."""

    def __init__(self, context: RunContext, targets: TargetOrchestrator) -> None:
        self._context = context
        self._targets = targets

    @staticmethod
    def run_scope() -> RunScope | None:
        """The ownership filter of the caller bound to this request, if any."""
        principal = current_principal()
        return principal.run_scope() if principal is not None else None

    def run_visible(self, identity: str) -> bool:
        return self._context.repository.run_visible(identity, self.run_scope())

    def read_run(self, identity: str, *, include_result: bool) -> tuple[Run, str | None]:
        return self._context.repository.read_run(
            identity, include_result=include_result, scope=self.run_scope()
        )

    def snapshot(self, snapshot_id: str, *, verify_files: bool = True) -> SnapshotPreview:
        return self._context.snapshots.load(snapshot_id, verify_files=verify_files)

    def get_run(self, identity: str, *, include_result: bool = True) -> Run:
        """Return a run, applying a current Fabric evaluation to its routing fields.

        The stored assessment is static. When a Fabric evaluation computed with the current
        compiler and rules exists, ``confirm_assessment`` overlays its target, wave, and
        effort so consumers of the legacy fields keep working, and ``routing_basis``
        says so. A run stored before assessment stopped compiling has no recorded basis and
        is returned unchanged: its stored routing already came from the compilers.
        """
        run, basis = self.read_run(identity, include_result=include_result)
        if run.result is None or run.status != "completed":
            return run
        if basis is None:
            return run.model_copy(update={"routing_basis": "compiler_confirmed"})
        confirmed = self._targets.confirmed_result(identity, run.result)
        if confirmed is None:
            return run
        return run.model_copy(update={"result": confirmed, "routing_basis": "compiler_confirmed"})

    def completed_run(self, identity: str, message: str) -> Run:
        """Return the run without its result, refusing with ``message`` until it completed."""
        run = self.get_run(identity, include_result=False)
        if run.status != "completed":
            raise ValueError(message)
        return run

    def get_run_status(self, identity: str) -> RunStatus:
        """Return lightweight run status without reading or validating result JSON."""
        run = self.get_run(identity, include_result=False)
        return RunStatus(
            id=run.id,
            snapshot_id=run.snapshot_id,
            status=run.status,
            processed=run.processed,
            total=run.total,
            cache_hits=run.cache_hits,
            assessment_type=run.assessment_type,
            error=run.error,
            timings=run.timings,
        )

    def list_runs(self, *, limit: int = 50, offset: int = 0) -> tuple[list[RunStatus], int]:
        """Return paginated lightweight run statuses the current caller may see, newest-first."""
        return self._context.repository.list_runs(
            limit=limit, offset=offset, scope=self.run_scope()
        )

    def evaluate_target(
        self, identity: str, platform_id: str, registry: TargetPlatformRegistry
    ) -> list[RunTargetEvaluation]:
        """Evaluate confirmed source assets with a registered target provider."""
        run, basis = self.read_run(identity, include_result=True)
        snapshot = self.snapshot(run.snapshot_id)
        return self._targets.evaluate_target(
            identity, run, basis, snapshot, platform_id, registry
        )

    def get_target_evaluations(self, identity: str, platform_id: str) -> list[RunTargetEvaluation]:
        """Return the last completed evaluation for one run and target."""
        self.get_run(identity, include_result=False)
        return self._targets.get_evaluations(identity, platform_id)

    def estimate_target_capacity(
        self, identity: str, platform_id: str, registry: TargetPlatformRegistry
    ) -> list[TargetCapacityResult]:
        """Estimate capacity for confirmed assets via a registered TargetCapacityProvider."""
        run = self.completed_run(
            identity, "Complete an assessment before estimating target capacity"
        )
        return self._targets.estimate_capacity(
            self.snapshot(run.snapshot_id), platform_id, registry
        )

    def ensure_fabric_fit(self, identity: str) -> Run:
        """Return the run with Fabric routing confirmed, evaluating it first when needed.

        Generation consumes the Fabric evaluation (the deployment bundle follows the confirmed
        target components), so it asks for it here instead of reading assessment output that
        was never routed. A run with nothing assessed has nothing to confirm.
        """
        run = self.get_run(identity)
        if (
            run.status == "completed"
            and run.result is not None
            and run.result.assessments
            and run.routing_basis == "static_mapping"
        ):
            self.evaluate_target(
                identity, FABRIC_PLATFORM_ID, TargetPlatformRegistry((FabricTargetProvider(),))
            )
            run = self.get_run(identity)
        return run
