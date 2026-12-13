"""Per-workflow assessment, neutral baselines, technical evidence, and the parse cache."""

from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from dataclasses import replace

from pydantic import TypeAdapter

from accelerator.runtime.capacity import estimate_source_capacity
from accelerator.runtime.db import DB_ERRORS
from accelerator.runtime.identity import assessment_cache_key, ir_cache_key, neutral_cache_key
from accelerator.runtime.models import SnapshotPreview
from accelerator.runtime.pricing_config import PricingConfigService
from accelerator.runtime.run_context import RunContext
from accelerator.runtime.run_reader import RunReader
from etl_migration_core.contracts.ir import EtlPackage, SourcePlatform
from etl_migration_core.contracts.spi import SourceFabricDesign, TargetCapacityResult
from etl_migration_core.intake.schemas import WorkflowCandidateResponse
from etl_migration_core.plugins import fault_detail
from etl_migration_core.sources.alteryx import AlteryxSourceAdapter
from etl_migration_core.sources.alteryx.graph import (
    WorkflowGraph,
    WorkflowParseError,
    redact,
)
from etl_migration_core.sources.base import (
    SourceCapacityAdapter,
    SourceFabricDesignAdapter,
    SourceTechnicalDetailsAdapter,
)
from etl_portfolio_assessment.evidence.extractor import (
    EvidenceResponse,
    etl_asset_evidence,
    workflow_evidence,
)
from etl_portfolio_assessment.service.application import neutral_assessment_responses
from etl_portfolio_assessment.service.schemas import (
    NeutralAssessmentResponse,
    NeutralEstateAssessmentResponse,
)
from etl_target_fabric.application import external_assessment_response
from etl_target_fabric.assessment.ir_assessment import assess_package
from etl_target_fabric.assessment.portfolio import assessment_response
from etl_target_fabric.assessment.schemas import WorkflowAssessmentResponse
from etl_target_fabric.assessment.support_matrix import alteryx_support_for, etl_support_for
from etl_target_fabric.assessment.workflow import assess_workflow
from etl_target_fabric.capacity.model import build_informatica_capacity_profile

ASSESSMENT_LIST = TypeAdapter(list[WorkflowAssessmentResponse])
NEUTRAL_LIST = TypeAdapter(list[NeutralAssessmentResponse])
IR_MEMORY_CACHE_SIZE = 4
# Infrastructure faults abort a run instead of failing one workflow.
_INFRASTRUCTURE_ERRORS: tuple[type[Exception], ...] = (*DB_ERRORS, OSError)

# Run lifecycle records keep the logger name operators already filter on.
logger = logging.getLogger("accelerator.runtime.runs")

AssessmentOutcome = tuple[
    list[WorkflowAssessmentResponse],
    str | None,
    int,
    list[NeutralAssessmentResponse],
    str | None,
    TargetCapacityResult | None,
]


def unexpected_failure(item: WorkflowCandidateResponse, error: Exception) -> str:
    """Record an unexpected fault as one failed workflow so the rest of the run completes."""
    logger.error("Unexpected fault while assessing %s", item.display_path, exc_info=error)
    return f"{item.display_path}: unexpected {redact(fault_detail(error))}"


def neutral_estate(
    snapshot: SnapshotPreview,
    assessments: list[NeutralAssessmentResponse],
    failures: list[str],
) -> NeutralEstateAssessmentResponse:
    return NeutralEstateAssessmentResponse(
        workflow_count=len(assessments),
        failed_count=len(failures),
        assessments=assessments,
        failures=failures,
        workflows=list(snapshot.workflows),
        skipped=list(snapshot.skipped),
    )


class ParsedWorkflowCache:
    """Parse each confirmed workflow once: a small in-memory LRU over the durable IR cache."""

    def __init__(self, context: RunContext) -> None:
        self._context = context
        self._lock = threading.Lock()
        self.memory: OrderedDict[str, EtlPackage] = OrderedDict()

    def parse(self, item: WorkflowCandidateResponse) -> EtlPackage:
        registry = self._context.source_registry
        repository = self._context.repository
        key = ir_cache_key(registry, item)
        with self._lock:
            mem_hit = self.memory.get(key)
            if mem_hit is not None:
                self.memory.move_to_end(key)
                return mem_hit
        cached = repository.cache_get("ir_cache", key)
        if cached is not None:
            package = EtlPackage.model_validate_json(cached)
        else:
            path = self._context.snapshots.local_path(item)
            detected = registry.detect(path, item.display_path)
            package = registry.parse(path, detected.match)
            repository.cache_put("ir_cache", key, package.model_dump_json())
        with self._lock:
            self.memory[key] = package
            self.memory.move_to_end(key)
            while len(self.memory) > IR_MEMORY_CACHE_SIZE:
                self.memory.popitem(last=False)
        return package

    def alteryx_graph(self, item: WorkflowCandidateResponse) -> WorkflowGraph:
        """Parse an Alteryx workflow once for the Fabric engines and seed the IR cache."""
        path = self._context.snapshots.local_path(item)
        adapter = AlteryxSourceAdapter()
        key = ir_cache_key(self._context.source_registry, item)
        if self._context.repository.cache_has("ir_cache", key):
            return adapter.legacy_graph(path)
        match = adapter.probe(path, item.display_path)
        if match is None:
            return adapter.legacy_graph(path)
        package, graph = adapter.parse_with_graph(path, match)
        self._context.repository.cache_put("ir_cache", key, package.model_dump_json())
        return graph


class AssessmentService:
    """Assess workflows with fault isolation; one workflow's failure never fails the run."""

    def __init__(
        self,
        context: RunContext,
        reader: RunReader,
        parsed: ParsedWorkflowCache,
        pricing: PricingConfigService,
    ) -> None:
        self._context = context
        self._reader = reader
        self._parsed = parsed
        self._pricing = pricing

    def assess_item(
        self,
        item: WorkflowCandidateResponse,
    ) -> tuple[list[WorkflowAssessmentResponse], str | None, int]:
        repository = self._context.repository
        key = assessment_cache_key(self._context.source_registry, item)
        cached = repository.cache_get("cache", key)
        try:
            if cached is not None:
                cached_value = json.loads(cached)
                assessments = (
                    ASSESSMENT_LIST.validate_python(cached_value)
                    if isinstance(cached_value, list)
                    else [WorkflowAssessmentResponse.model_validate(cached_value)]
                )
                return assessments, None, 1
            path = self._context.snapshots.local_path(item)
            if item.source_platform is SourcePlatform.ALTERYX:
                graph = self._parsed.alteryx_graph(item)
                assessments = [
                    WorkflowAssessmentResponse.model_validate(
                        replace(assess_workflow(path, graph=graph), path=item.display_path)
                    )
                ]
            elif isinstance(item.source_platform, SourcePlatform):
                parsed = self._parsed.parse(item)
                assessments = [
                    assessment_response(
                        item.display_path,
                        assessment,
                        capacity_profile=(
                            build_informatica_capacity_profile(parsed, asset)
                            if parsed.source_platform
                            in {
                                SourcePlatform.INFORMATICA_POWERCENTER,
                                SourcePlatform.INFORMATICA_IDMC,
                            }
                            else None
                        ),
                    )
                    for asset, assessment in zip(
                        parsed.assets,
                        assess_package(parsed),
                        strict=True,
                    )
                ]
            else:
                parsed = self._parsed.parse(item)
                assessments = [
                    external_assessment_response(assessment)
                    for assessment in neutral_assessment_responses(parsed, item.display_path)
                ]
            repository.cache_put(
                "cache",
                key,
                json.dumps([assessment.model_dump(mode="json") for assessment in assessments]),
            )
            return assessments, None, 0
        except (WorkflowParseError, ValueError, json.JSONDecodeError) as error:
            return [], f"{item.display_path}: {redact(str(error))}", 0
        except _INFRASTRUCTURE_ERRORS:
            raise
        except Exception as error:  # noqa: BLE001 - one workflow's fault must not fail the run
            return [], unexpected_failure(item, error), 0

    def assess_neutral_item(
        self,
        item: WorkflowCandidateResponse,
    ) -> tuple[list[NeutralAssessmentResponse], str | None]:
        repository = self._context.repository
        key = neutral_cache_key(item)
        cached = repository.cache_get("cache", key)
        try:
            if cached is not None:
                return NEUTRAL_LIST.validate_json(cached), None
            parsed = self._parsed.parse(item)
            neutral = neutral_assessment_responses(parsed, item.display_path)
            repository.cache_put("cache", key, NEUTRAL_LIST.dump_json(neutral).decode("utf-8"))
            return neutral, None
        except (WorkflowParseError, ValueError, json.JSONDecodeError) as error:
            return [], f"{item.display_path}: {redact(str(error))}"
        except _INFRASTRUCTURE_ERRORS:
            raise
        except Exception as error:  # noqa: BLE001 - one workflow's fault must not fail the run
            return [], unexpected_failure(item, error)

    def assess_item_with_neutral(self, item: WorkflowCandidateResponse) -> AssessmentOutcome:
        assessments, failure, hit = self.assess_item(item)
        neutral, neutral_failure = self.assess_neutral_item(item)
        return (
            assessments,
            failure,
            hit,
            neutral,
            neutral_failure,
            self.source_capacity_item(item),
        )

    def source_capacity_item(
        self,
        item: WorkflowCandidateResponse,
    ) -> TargetCapacityResult | None:
        adapter = self._context.source_registry.get(item.adapter_id)
        if not isinstance(adapter, SourceCapacityAdapter):
            return None
        return estimate_source_capacity(
            adapter,
            self._parsed.parse(item),
            self._pricing.active_pricing_profile(),
        )

    def assess_neutral(self, identity: str) -> NeutralEstateAssessmentResponse:
        """Assess the confirmed run snapshot without target-specific routing."""
        run = self._reader.completed_run(
            identity, "Complete an assessment before building a neutral baseline"
        )
        snapshot = self._reader.snapshot(run.snapshot_id)
        assessments: list[NeutralAssessmentResponse] = []
        failures: list[str] = []
        for item in snapshot.workflows:
            item_assessments, failure = self.assess_neutral_item(item)
            assessments.extend(item_assessments)
            if failure is not None:
                failures.append(failure)
        result = neutral_estate(snapshot, assessments, failures)
        self._context.repository.save_neutral_assessment(identity, result.model_dump_json())
        return result

    def get_neutral_assessment(self, identity: str) -> NeutralEstateAssessmentResponse:
        """Return the saved neutral baseline for a run."""
        self._reader.get_run(identity, include_result=False)
        saved = self._context.repository.neutral_assessment(identity)
        if saved is None:
            raise KeyError("No neutral baseline exists for this run")
        return NeutralEstateAssessmentResponse.model_validate_json(saved)

    def supports_technical_details(self, identity: str) -> bool:
        """Return whether every source in a completed run exposes technical evidence."""
        run = self._reader.get_run(identity, include_result=False)
        if run.status != "completed":
            return False
        snapshot = self._reader.snapshot(run.snapshot_id, verify_files=False)
        for item in snapshot.workflows:
            if isinstance(item.source_platform, SourcePlatform):
                continue
            adapter = self._context.source_registry.get(item.adapter_id)
            if (
                not isinstance(adapter, SourceTechnicalDetailsAdapter)
                or not adapter.supports_technical_details()
            ):
                return False
        return True

    def source_fabric_design(
        self,
        identity: str,
        workflow_index: int,
    ) -> SourceFabricDesign | None:
        """Return source-plugin planning guidance for one assessed asset."""
        run = self._reader.get_run(identity)
        if run.result is None or not 0 <= workflow_index < len(run.result.assessments):
            raise KeyError("Workflow index not found")
        assessment = run.result.assessments[workflow_index]
        snapshot = self._reader.snapshot(run.snapshot_id, verify_files=False)
        for item in snapshot.workflows:
            adapter = self._context.source_registry.get(item.adapter_id)
            if not isinstance(adapter, SourceFabricDesignAdapter):
                continue
            package = self._parsed.parse(item)
            asset = next(
                (
                    candidate
                    for candidate in package.assets
                    if candidate.native_id == assessment.native_id
                ),
                None,
            )
            if asset is not None:
                return adapter.build_fabric_design(package, asset)
        return None

    def evidence(self, identity: str, workflow_index: int | None = None) -> EvidenceResponse:
        run = self._reader.completed_run(
            identity, "Complete the assessment before inspecting evidence"
        )
        snapshot = self._reader.snapshot(run.snapshot_id, verify_files=False)
        if workflow_index is not None and not 0 <= workflow_index < len(snapshot.workflows):
            raise KeyError("Workflow index not found")
        indices = (
            [workflow_index]
            if workflow_index is not None
            else list(range(min(len(snapshot.workflows), 100)))
        )
        workflows = []
        nodes = 0
        size = 0
        for index in indices:
            if nodes >= 10_000:
                break
            item = snapshot.workflows[index]
            self._context.snapshots.verify_item(item)
            if item.source_platform is SourcePlatform.ALTERYX:
                asset_evidence = [
                    workflow_evidence(
                        self._context.snapshots.local_path(item),
                        item.display_path,
                        index,
                        support_classifier=alteryx_support_for,
                    )
                ]
            else:
                package = self._parsed.parse(item)
                asset_evidence = [
                    etl_asset_evidence(
                        package,
                        asset,
                        item.display_path,
                        index,
                        support_classifier=etl_support_for,
                    )
                    for asset in package.assets
                ]
            for evidence in asset_evidence:
                if evidence.source_sha256 and evidence.source_sha256 != item.sha256:
                    raise ValueError("Confirmed workflow changed; review the selection again")
                size += len(evidence.model_dump_json().encode("utf-8"))
                if size > 3 * 1024 * 1024:
                    if workflow_index is not None:
                        raise ValueError("Workflow evidence exceeds the view limit")
                    break
                workflows.append(evidence)
                nodes += len(evidence.nodes)
        response = EvidenceResponse(
            run_id=identity,
            snapshot_id=run.snapshot_id,
            total_workflows=len(snapshot.workflows),
            workflows=workflows,
            truncated=len(workflows)
            < (1 if workflow_index is not None else len(snapshot.workflows)),
        )
        if len(response.model_dump_json()) > 4 * 1024 * 1024:
            raise ValueError("Evidence exceeds the view limit; inspect one workflow at a time")
        return response
