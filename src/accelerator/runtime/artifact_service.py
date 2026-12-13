"""Write, stage, package, publish, and verify generated Fabric artifacts."""

from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from accelerator.runtime.generation_service import ALL_TARGETS, GenerationService
from accelerator.runtime.limits import ensure_free_space
from accelerator.runtime.models import ArtifactPublication, Run
from accelerator.runtime.publications import PublicationService
from accelerator.runtime.run_context import RunContext
from accelerator.runtime.run_reader import RunReader
from accelerator.settings import bind_log_context
from etl_target_fabric.compilers.alteryx import Candidate, Target
from etl_target_fabric.delivery.artifact_writer import (
    ArtifactWriteResult,
    build_candidate_package,
    build_workflow_package,
    write_candidates,
    write_selected_candidates,
)

# Run lifecycle records keep the logger name operators already filter on.
logger = logging.getLogger("accelerator.runtime.runs")


class ArtifactService:
    """Persist definitions below ``artifact_root`` or in isolated scratch directories."""

    def __init__(
        self,
        context: RunContext,
        reader: RunReader,
        generation: GenerationService,
        publications: PublicationService,
    ) -> None:
        self._context = context
        self._reader = reader
        self._generation = generation
        self._publications = publications

    def _require_generatable_run(self, identity: str) -> Run:
        if not re.fullmatch(r"[a-f0-9]{32}", identity):
            raise ValueError("Run ID must be a 32-character lowercase hexadecimal value")
        run = self._reader.ensure_fabric_fit(identity)
        if run.status != "completed":
            raise ValueError("Complete an assessment before generating candidates")
        return run

    def _write_artifacts(
        self,
        identity: str,
        targets: tuple[Target, ...],
        *,
        artifact_root: Path | None = None,
        write_plan: bool = True,
    ) -> dict[Target, ArtifactWriteResult]:
        run = self._require_generatable_run(identity)
        needed = tuple(dict.fromkeys((*targets, *(ALL_TARGETS if write_plan else ()))))
        generated = self._generation.generate_targets(
            self._reader.snapshot(run.snapshot_id), needed
        )
        root = artifact_root if artifact_root is not None else self._context.artifact_root
        return {
            target: write_candidates(
                run_id=identity,
                target=target,
                artifact_root=root,
                generate_fn=generated.__getitem__,
                assessments=run.result.assessments if run.result else [],
                write_plan=write_plan,
            )
            for target in targets
        }

    def candidate_package(self, identity: str, target: Target) -> bytes:
        """Build a byte-stable archive from an isolated set of Fabric definitions."""
        with tempfile.TemporaryDirectory(
            prefix="candidate-package-", dir=self._context.root
        ) as directory:
            persisted = self._write_artifacts(
                identity, (target,), artifact_root=Path(directory), write_plan=False
            )[target]
            return build_candidate_package(persisted, target)

    def preview_candidates(self, identity: str, target: Target) -> list[Candidate]:
        """Generate candidate previews without changing the shared artifact directory."""
        with tempfile.TemporaryDirectory(
            prefix="candidate-preview-", dir=self._context.root
        ) as directory:
            return self._write_artifacts(
                identity, (target,), artifact_root=Path(directory), write_plan=False
            )[target].candidates

    def workflow_package(self, identity: str, workflow: str) -> tuple[bytes, str]:
        """Build a byte-stable archive for one workflow and all generated items."""
        with tempfile.TemporaryDirectory(
            prefix="workflow-package-", dir=self._context.root
        ) as directory:
            root = Path(directory)
            results = self._write_artifacts(identity, ALL_TARGETS, artifact_root=root)
            candidates = [
                candidate for result in results.values() for candidate in result.candidates
            ]
            return build_workflow_package(
                artifact_root=root,
                candidates=candidates,
                workflow=workflow,
            )

    def write_artifacts(
        self, identity: str, target: Target, *, write_plan: bool = True
    ) -> ArtifactWriteResult:
        """Persist target definitions below generated-fabric-workflows/<workflow>."""
        return self._write_artifacts(identity, (target,), write_plan=write_plan)[target]

    def write_all_artifacts(self, identity: str) -> dict[Target, ArtifactWriteResult]:
        """Persist each target while sharing generated candidates across plans."""
        return self._write_artifacts(identity, ALL_TARGETS)

    def write_selected_artifacts(
        self,
        identity: str,
        targets_by_workflow: Mapping[str, Sequence[Target]],
        *,
        write_plan: bool = True,
        clean_unselected_targets: bool = False,
    ) -> ArtifactWriteResult:
        """Persist only the selected workflow/target pairs below ``artifact_root``."""
        run = self._require_generatable_run(identity)
        needed: tuple[Target, ...] = tuple(
            target
            for target in ALL_TARGETS
            if any(target in selected for selected in targets_by_workflow.values())
        )
        if not needed:
            return ArtifactWriteResult(self._context.artifact_root.resolve(), [])
        generated = self._generation.generate_targets(
            self._reader.snapshot(run.snapshot_id), needed
        )
        return write_selected_candidates(
            run_id=identity,
            artifact_root=self._context.artifact_root,
            targets_by_workflow=targets_by_workflow,
            generate_fn=generated.__getitem__,
            assessments=run.result.assessments if run.result else [],
            write_plan=write_plan,
            clean_unselected_targets=clean_unselected_targets,
        )

    @contextmanager
    def stage_all_artifacts(
        self, identity: str
    ) -> Iterator[dict[Target, ArtifactWriteResult]]:
        """Stage all targets for the lifetime of an isolated deployment plan."""
        with tempfile.TemporaryDirectory(
            prefix="deployment-plan-", dir=self._context.root
        ) as directory:
            yield self._write_artifacts(identity, ALL_TARGETS, artifact_root=Path(directory))

    def publish_artifacts(self, identity: str) -> ArtifactPublication:
        """Publish all targets atomically to a run-scoped content-addressed directory."""
        self._reader.completed_run(
            identity, "Complete an assessment before publishing artifacts"
        )
        ensure_free_space(
            self._context.root, self._context.min_free_bytes, operation="publish artifacts"
        )
        with bind_log_context(run_id=identity):
            publication = self._publications.publish(
                identity,
                stage_artifacts=lambda staging: self._write_artifacts(
                    identity, ALL_TARGETS, artifact_root=staging
                ),
            )
            logger.info("Run %s published artifacts %s", identity, publication.digest)
        self._context.audit.record(
            "publication.publish", run_id=identity, details={"digest": publication.digest}
        )
        return publication

    def verify_publication(self, identity: str, digest: str) -> ArtifactPublication:
        """Verify a local publication's manifest and every listed artifact."""
        self._reader.get_run(identity, include_result=False)
        try:
            return self._publications.verify(identity, digest)
        except ValueError as error:
            logger.warning(
                "Publication %s for run %s failed verification: %s", digest[:64], identity, error
            )
            raise

    def verify_staged_publication(self, identity: str, digest: str, staged_root: Path) -> str:
        """Check regenerated artifacts against a publication and return its manifest byte hash."""
        self._reader.get_run(identity, include_result=False)
        return self._publications.verify_staged(identity, digest, staged_root)

    def open_publication_package(self, identity: str, digest: str) -> BinaryIO:
        """Return the deterministic ZIP as a rewound spooled file; the caller closes it."""
        self._reader.get_run(identity, include_result=False)
        return self._publications.open_package(identity, digest)
