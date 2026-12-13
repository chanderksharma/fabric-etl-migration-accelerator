"""Stateless target-neutral portfolio assessment application facade."""

from __future__ import annotations

from pathlib import Path

from etl_migration_core.contracts.ir import EtlPackage
from etl_migration_core.intake.discovery import DiscoveryService
from etl_migration_core.sources.base import SourceParseError
from etl_migration_core.sources.defaults import create_default_registry
from etl_migration_core.sources.registry import SourceAdapterRegistry
from etl_portfolio_assessment.assessment.engine import assess_package_neutral
from etl_portfolio_assessment.assessment.workload_profile import extract_workload_profile
from etl_portfolio_assessment.evidence.extractor import (
    WorkflowEvidence,
    etl_asset_evidence,
    safe_text,
)
from etl_portfolio_assessment.service.schemas import (
    DiscoverySummaryResponse,
    NeutralAssessmentResponse,
    NeutralComponentResponse,
    NeutralEstateAssessmentResponse,
    SkippedItemResponse,
    WorkflowCandidateResponse,
)


class PortfolioAssessmentApplication:
    """Coordinate discovery and target-neutral portfolio assessment."""

    def __init__(
        self,
        discovery: DiscoveryService | None = None,
        source_registry: SourceAdapterRegistry | None = None,
    ) -> None:
        self._source_registry = source_registry or create_default_registry()
        self._discovery = discovery or DiscoveryService(source_registry=self._source_registry)

    def preview(self, path: Path) -> DiscoverySummaryResponse:
        """Build a pre-run discovery summary for an untrusted local path."""
        return DiscoverySummaryResponse.from_summary(self._discovery.discover(path))

    def assess_neutral(self, path: Path) -> NeutralEstateAssessmentResponse:
        """Assess discovered assets purely by source semantics without target bias."""
        summary = self._discovery.discover(path)
        assessments: list[NeutralAssessmentResponse] = []
        failures: list[str] = []
        for candidate in summary.workflows:
            try:
                with self._discovery.staged_workflow(candidate) as workflow_path:
                    detected = self._source_registry.detect(
                        workflow_path,
                        candidate.display_path,
                    )
                    package = self._source_registry.parse(
                        workflow_path,
                        detected.match,
                    )
                    assessments.extend(
                        neutral_assessment_responses(package, candidate.display_path)
                    )
            except SourceParseError as error:
                failures.append(safe_text(str(error)))
            except ValueError as error:
                failures.append(safe_text(f"{candidate.display_path}: {error}"))
            except Exception as error:  # noqa: BLE001 - one workflow's fault must not fail the estate
                failures.append(_unexpected_failure(candidate.display_path, error))
        return NeutralEstateAssessmentResponse(
            workflow_count=len(assessments),
            failed_count=len(failures),
            assessments=assessments,
            failures=failures,
            workflows=[
                WorkflowCandidateResponse.model_validate(candidate)
                for candidate in summary.workflows
            ],
            skipped=[SkippedItemResponse.model_validate(item) for item in summary.skipped],
        )

    def inspect_evidence(self, path: Path) -> list[WorkflowEvidence]:
        """Extract redacted graph evidence with per-file fault isolation."""
        summary = self._discovery.discover(path)
        items: list[WorkflowEvidence] = []
        for index, candidate in enumerate(summary.workflows):
            try:
                with self._discovery.staged_workflow(candidate) as workflow_path:
                    detected = self._source_registry.detect(
                        workflow_path,
                        candidate.display_path,
                    )
                    package = self._source_registry.parse(
                        workflow_path,
                        detected.match,
                    )
                    items.extend(
                        etl_asset_evidence(package, asset, candidate.display_path, index)
                        for asset in package.assets
                    )
            except Exception as error:  # noqa: BLE001 - one workflow's fault must not fail the estate
                finding = (
                    safe_text(str(error))
                    if isinstance(error, (SourceParseError, ValueError))
                    else _unexpected_failure(candidate.display_path, error)
                )
                items.append(
                    WorkflowEvidence(
                        workflow_index=index,
                        workflow_path=candidate.display_path,
                        source_sha256=candidate.sha256,
                        parse_status="failed",
                        findings=[finding],
                    )
                )
        return items


def _unexpected_failure(display_path: str, error: Exception) -> str:
    """Describe an unexpected per-workflow fault without leaking secrets or tracebacks."""
    return safe_text(f"{display_path}: unexpected {type(error).__name__}: {error}")


def neutral_assessment_responses(
    package: EtlPackage, display_path: str
) -> list[NeutralAssessmentResponse]:
    """Build target-neutral responses for every asset in a parsed package."""
    assessments: list[NeutralAssessmentResponse] = []
    for asset, item in zip(package.assets, assess_package_neutral(package), strict=True):
        asset_path = "/".join(part for part in (item.folder, item.name) if part)
        display = f"{display_path}!{asset_path}" if asset_path else display_path
        assessments.append(
            NeutralAssessmentResponse(
                path=display,
                native_id=item.native_id,
                name=item.name,
                folder=item.folder,
                source_platform=item.source_platform,
                source_product=item.source_product,
                business_domain=item.business_domain,
                asset_type=item.asset_type,
                component_count=item.component_count,
                connection_count=item.connection_count,
                inventory=[
                    NeutralComponentResponse.model_validate(entry) for entry in item.inventory
                ],
                complexity_score=item.complexity_score,
                complexity_band=item.complexity_band,
                intrinsic_effort_days=item.intrinsic_effort_days,
                wave_tier=item.wave_tier,
                unknown_components=list(item.unknown_components),
                dependencies=list(item.dependencies),
                data_sources=list(item.data_sources),
                rules_version=item.rules_version,
                workload_profile=extract_workload_profile(package, asset),
            )
        )
    return assessments
