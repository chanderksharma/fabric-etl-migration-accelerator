"""Pydantic models returned by the run service and exposed by the local API."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, TypeAdapter

from etl_migration_core.contracts.spi import TargetEvaluation
from etl_target_fabric.assessment.schemas import DiscoverySummaryResponse, EstateAssessmentResponse
from etl_target_fabric.compilers.alteryx import Candidate, Target

RunState = Literal["queued", "running", "completed", "failed", "cancelled"]
RoutingBasis = Literal["static_mapping", "compiler_confirmed"]


@dataclass(frozen=True, slots=True)
class ClaimedWork:
    """A run or generation job a worker holds under fencing ``epoch``."""

    kind: Literal["run", "generation_job"]
    identity: str
    epoch: int
    run_id: str
    target: Target | None = None

    @property
    def key(self) -> str:
        return self.identity if self.kind == "run" else f"job:{self.identity}"


class SnapshotPreview(DiscoverySummaryResponse):
    snapshot_id: str
    business_domains: dict[str, str] = Field(default_factory=dict)


class WorkflowAssignment(BaseModel):
    """Editable business metadata for one discovered workflow or package asset."""

    key: str
    display_path: str
    business_domain: str = "Unassigned"
    business_owner: str = "Unassigned"


class Run(BaseModel):
    id: str
    snapshot_id: str
    status: RunState
    processed: int
    total: int
    cache_hits: int
    assessment_type: str | None = None
    error: str | None = None
    timings: dict[str, float] | None = None
    # How the Fabric target, wave, and effort in ``result`` were decided. Assessment alone
    # is a static mapping; a stored Fabric evaluation confirms it with the compilers.
    routing_basis: RoutingBasis = "static_mapping"
    business_domains: dict[str, str] = Field(default_factory=dict)
    business_owners: dict[str, str] = Field(default_factory=dict)
    result: EstateAssessmentResponse | None = None


class RunStatus(BaseModel):
    """Lightweight status view without serialized portfolio payload."""

    id: str
    snapshot_id: str
    status: RunState
    processed: int
    total: int
    cache_hits: int
    assessment_type: str | None = None
    error: str | None = None
    timings: dict[str, float] | None = None


class RunTargetEvaluation(BaseModel):
    """Target evaluation linked to a source asset in a confirmed run."""

    source_path: str
    asset_id: str
    asset_name: str
    ir_version: str
    provider_version: str
    evaluation: TargetEvaluation
    # Join key to the portfolio assessment entry this evaluation confirms, and the
    # versions it was computed with. Both are set for the Fabric evaluation of built-in
    # sources and absent for other targets.
    assessment_path: str | None = None
    evaluation_key: str | None = None


class GenerationJob(BaseModel):
    """Durable generation request. Completed jobs carry candidates; they do not write files."""

    id: str
    run_id: str
    target: Target
    status: RunState
    attempts: int = 0
    error: str | None = None
    candidates: list[Candidate] | None = None


class ArtifactPublication(BaseModel):
    """Content-addressed, run-scoped local artifact publication."""

    run_id: str
    digest: str
    root: Path


TARGET_EVALUATION_LIST = TypeAdapter(list[RunTargetEvaluation])
