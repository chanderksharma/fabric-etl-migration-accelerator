"""FastAPI + Jinja2 + HTMX router for the Python analyst workbench."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, cast

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from accelerator import __version__
from accelerator.delivery.base import DeploymentTarget
from accelerator.delivery.github import GitHubDeploymentResult, GitHubDeploymentSelection
from accelerator.delivery.gitlab import GitLabDeploymentResult, GitLabDeploymentSelection
from accelerator.runtime.features import (
    FEATURE_DEFINITIONS,
    FeatureFlags,
    FeatureKey,
    feature_name,
)
from accelerator.runtime.models import Run, RunStatus, SnapshotPreview, WorkflowAssignment
from accelerator.runtime.runs import RunService
from accelerator.server.sharepoint import SharePointIntakeError, stage_sharepoint_folder
from accelerator.server.uploads import stage_uploads
from accelerator.settings import Settings
from accelerator.ui.graph_svg import (
    compute_graph_shape,
    render_workflow_svg,
    support_metadata,
)
from accelerator.ui.readiness import (
    build_leadership_governance,
    summarize_connector_readiness,
)
from etl_migration_core.contracts.spi import PricingDiscountProfile, TargetCapacityResult
from etl_migration_core.intake.archive import InputRejectedError
from etl_migration_core.sources.base import SourceFileDiscoveryAdapter
from etl_migration_core.targets.registry import TargetPlatformRegistry
from etl_portfolio_assessment.evidence.extractor import EvidenceResponse, WorkflowEvidence
from etl_target_fabric.assessment.schemas import WorkflowAssessmentResponse
from etl_target_fabric.capacity.model import (
    CapacityPortfolioEstimate,
    CapacitySettings,
    CapacityUpdate,
    CapacityWorkflowInput,
)
from etl_target_fabric.compilers.alteryx import Candidate, Target
from etl_target_fabric.delivery.deployer import dry_run

UI_ROOT = Path(__file__).resolve().parent
TEMPLATES_DIR = UI_ROOT / "templates"
STATIC_DIR = UI_ROOT / "static"


def _compute_asset_version() -> str:
    digest = hashlib.sha256()
    for name in ("app.css", "app.js"):
        asset_path = STATIC_DIR / name
        if asset_path.is_file():
            digest.update(asset_path.read_bytes())
    return digest.hexdigest()[:10]


_ASSET_VERSION = _compute_asset_version()
_FABRIC_TARGETS: tuple[Target, ...] = ("dataflow", "notebook", "pipeline")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["asset_version"] = _ASSET_VERSION

_WAVE_SPECS: tuple[tuple[str, str, str], ...] = (
    (
        "Wave 1",
        "Wave 1",
        "Low-complexity Dataflow route. Resolve prerequisites and source bindings.",
    ),
    (
        "Pilot",
        "Wave 2",
        "Notebook or Pipeline route, Low combined route, Medium Dataflow, "
        "or minor unsupported work.",
    ),
    (
        "Wave 2",
        "Wave 3",
        "High-complexity native route or Medium/High combined Fabric solution.",
    ),
    (
        "Redesign",
        "Wave 4",
        "Custom build route or three or more unsupported component types.",
    ),
)
_WAVE_LABEL_MAP: dict[str, str] = {raw: label for raw, label, _ in _WAVE_SPECS}
_WAVE_ORDER: dict[str, int] = {raw: idx for idx, (raw, _, _) in enumerate(_WAVE_SPECS)}


def wave_display(raw_wave: str) -> str:
    """Normalize engine wave token into consistent Wave 1-4 presentation label."""
    return _WAVE_LABEL_MAP.get(raw_wave, raw_wave)


def implementation_route_display(raw_target: str) -> str:
    """Present internal routing tokens as clear implementation outcomes."""
    return {
        "Mixed Fabric solution": "Combined Fabric solution",
        "Manual rework": "Custom build",
    }.get(raw_target, raw_target)


templates.env.filters["wave_label"] = wave_display
templates.env.filters["implementation_route"] = implementation_route_display


@dataclass(frozen=True)
class PortfolioSummary:
    total: int
    total_tools: int
    total_connections: int
    avg_complexity: float
    total_effort: float
    native_ready: int
    clean_native: int
    native_with_findings: int
    ready_pct: int
    manual_rework: int
    custom_build_reason: str
    high_complexity: int
    total_findings: int
    total_dependencies: int
    total_endpoints: int
    by_target: list[tuple[str, int]]
    by_wave: list[tuple[str, int, float]]
    complexity_bars: list[tuple[str, int, str]]
    top_workflow: tuple[int, WorkflowAssessmentResponse] | None
    projected_sku: str
    capacity_context: str


@dataclass(frozen=True)
class WaveSummary:
    value: str
    label: str
    guidance: str
    count: int
    effort: float
    target_summary: str


@dataclass(frozen=True)
class SourceFamilyOption:
    value: str
    label: str
    accept: str
    platforms: frozenset[str]
    folder_supported: bool


def _safe_capacity(
    service: RunService,
    run: Run | None,
    business_domain: str = "",
) -> CapacityPortfolioEstimate | None:
    if run is None or run.status != "completed":
        return None
    try:
        return service.get_capacity(run.id, business_domain)
    except (KeyError, ValueError):
        return None


def _safe_source_capacity(
    service: RunService,
    run: Run | None,
    business_domain: str = "",
) -> list[TargetCapacityResult]:
    if run is None or run.status != "completed":
        return []
    try:
        return service.get_source_capacity(run.id, business_domain)
    except KeyError:
        return []


def _uploaded_preview_target(staged: list[Path], directory: Path) -> Path:
    if len(staged) == 1 and staged[0].suffix.lower() in {".zip", ".yxzp"}:
        return staged[0]
    return directory


def _source_family_options(service: RunService) -> tuple[SourceFamilyOption, ...]:
    options = [
        SourceFamilyOption(
            value="alteryx",
            label="Alteryx (.yxmd, .yxmc, .yxwz, .yxzp)",
            accept=".yxmd,.yxmc,.yxwz,.yxzp,.zip,.csv",
            platforms=frozenset({"alteryx"}),
            folder_supported=True,
        ),
        SourceFamilyOption(
            value="informatica",
            label="Informatica (PowerCenter XML / IDMC ZIP)",
            accept=".xml,.zip,.csv",
            platforms=frozenset({"informatica_powercenter", "informatica_idmc"}),
            folder_supported=True,
        ),
    ]
    for adapter in service.source_registry.adapters:
        if service.source_registry.origin_of(adapter.adapter_id) == "builtin":
            continue
        extensions = (
            tuple(adapter.supported_extensions)
            if isinstance(adapter, SourceFileDiscoveryAdapter)
            else ()
        )
        suffix = f" ({', '.join(extensions)})" if extensions else ""
        options.append(
            SourceFamilyOption(
                value=str(adapter.platform),
                label=f"{adapter.product}{suffix}",
                accept=",".join((*extensions, ".csv")),
                platforms=frozenset({str(adapter.platform)}),
                folder_supported=False,
            )
        )
    return tuple(options)


def _intake_source_context(
    service: RunService,
    source_family: str,
) -> dict[str, object]:
    options = _source_family_options(service)
    selected = next(
        (option for option in options if option.value == source_family),
        options[0],
    )
    return {
        "source_family": selected.value,
        "source_family_options": options,
        "source_accept": selected.accept,
        "source_folder_supported": selected.folder_supported,
        "feature_flags": service.feature_flags(),
    }


def _validate_source_family(
    snapshot: SnapshotPreview,
    source_family: str,
    service: RunService,
) -> None:
    option = next(
        (
            candidate
            for candidate in _source_family_options(service)
            if candidate.value == source_family
        ),
        None,
    )
    if option is None:
        raise ValueError("Select one of the registered source families")
    expected = option.platforms
    detected = {str(item.source_platform) for item in snapshot.workflows}
    if not detected:
        raise ValueError(
            f"No supported {option.label} input was discovered"
        )
    unexpected = detected - expected
    if unexpected:
        found = ", ".join(sorted(unexpected))
        raise ValueError(
            f"Selected source family is {option.label}, "
            f"but the input contains: {found}"
        )


_COMPONENT_TO_TARGET: dict[str, Target] = {
    "Dataflow Gen2": "dataflow",
    "Fabric Notebook": "notebook",
    "Fabric Pipeline": "pipeline",
}


def _recommended_targets_for(wf: WorkflowAssessmentResponse) -> tuple[Target, ...]:
    """Return the compiler target kind(s) matching a workflow's confirmed Fabric recommendation."""
    found: list[Target] = []
    for comp in wf.target_components:
        mapped = _COMPONENT_TO_TARGET.get(comp)
        if mapped and mapped not in found:
            found.append(mapped)
    if not found and wf.recommended_target in _COMPONENT_TO_TARGET:
        found.append(_COMPONENT_TO_TARGET[wf.recommended_target])
    return tuple(found) if found else ("notebook",)


def _recommended_deployment_target(wf: WorkflowAssessmentResponse) -> DeploymentTarget:
    """Resolve the single CI/CD DeploymentTarget matching a workflow's confirmed Fabric route."""
    rec = _recommended_targets_for(wf)
    if len(rec) > 1:
        return "bundle"
    return rec[0]


def _deployment_counts(assessments: list[WorkflowAssessmentResponse]) -> dict[str, int]:
    counts = {"dataflow": 0, "notebook": 0, "pipeline": 0, "manual": 0}
    for wf in assessments:
        if wf.recommended_target == "Manual rework":
            counts["manual"] += 1
            continue
        for t in _recommended_targets_for(wf):
            counts[t] += 1
    return counts


def _projected_sku(estimate: CapacityPortfolioEstimate | None) -> str:
    if estimate is None or estimate.status == "not_available":
        return "Not available"
    for sc in estimate.scenarios:
        if sc.name == "Balance":
            return sc.recommended_sku
    return estimate.scenarios[0].recommended_sku if estimate.scenarios else "Not available"


def _review_priority(value: int, medium: int, high: int) -> str:
    if value >= high:
        return "High"
    if value >= medium:
        return "Medium"
    return "Low"


def _tool_mapping_bars(assessments: list[WorkflowAssessmentResponse]) -> list[tuple[str, int, str]]:
    rewrite = 0
    new_impl = 0
    neutral = 0
    for wf in assessments:
        for t in wf.tools:
            if t.support in {"dataflow", "pipeline", "supported", "native"}:
                rewrite += t.count
            elif t.support in {"notebook", "manual", "unsupported", "partial"}:
                new_impl += t.count
            else:
                neutral += t.count
    return [
        ("Rewrite in Fabric", rewrite, "ok"),
        ("New implementation / Custom build", new_impl, "warn"),
        ("No equivalent needed", neutral, "info"),
    ]


def _summarize_waves(assessments: list[WorkflowAssessmentResponse]) -> list[WaveSummary]:
    by_wave_count: Counter[str] = Counter()
    by_wave_effort: defaultdict[str, float] = defaultdict(float)
    by_wave_targets: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for wf in assessments:
        by_wave_count[wf.migration_wave] += 1
        by_wave_effort[wf.migration_wave] += wf.estimated_effort_days
        by_wave_targets[wf.migration_wave][wf.recommended_target] += 1

    summaries: list[WaveSummary] = []
    known = {w[0] for w in _WAVE_SPECS}
    for value, label, guidance in _WAVE_SPECS:
        t_counts = by_wave_targets[value]
        t_summary = " · ".join(
            f"{count} {implementation_route_display(target)}"
            for target, count in t_counts.most_common()
        )
        summaries.append(
            WaveSummary(
                value=value,
                label=label,
                guidance=guidance,
                count=by_wave_count[value],
                effort=round(by_wave_effort[value], 1),
                target_summary=t_summary,
            )
        )
    for extra in sorted(set(by_wave_count) - known):
        t_counts = by_wave_targets[extra]
        summaries.append(
            WaveSummary(
                value=extra,
                label=extra,
                guidance="Additional engine wave allocation.",
                count=by_wave_count[extra],
                effort=round(by_wave_effort[extra], 1),
                target_summary=" · ".join(
                    f"{count} {implementation_route_display(target)}"
                    for target, count in t_counts.most_common()
                ),
            )
        )
    return summaries


def _summarize_custom_build_reason(
    assessments: list[WorkflowAssessmentResponse],
) -> str:
    """Summarize why custom-build workflows could not be auto-generated."""
    custom_items = [a for a in assessments if a.recommended_target == "Manual rework"]
    if not custom_items:
        return ""
    assessed_names = {
        Path(a.path.split("!", 1)[0]).name.casefold() for a in assessments if a.path
    }
    reasons: list[str] = []
    macro_deps: list[str] = []
    other_deps: list[str] = []
    unsupported_tools: list[str] = []
    for item in custom_items:
        for dep in item.dependencies:
            clean_dep = dep.strip()
            if not clean_dep:
                continue
            if clean_dep.casefold().endswith(".yxmc"):
                macro_deps.append(clean_dep)
            else:
                other_deps.append(clean_dep)
        for tool in item.unsupported_tools:
            clean_tool = tool.strip()
            if clean_tool and clean_tool not in unsupported_tools:
                unsupported_tools.append(clean_tool)

    if macro_deps:
        missing_macro = any(
            Path(dep).name.casefold() not in assessed_names for dep in macro_deps
        )
        reasons.append("macro not available" if missing_macro else "macro dependency")
    elif any("macro" in (item.recommendation_reason or "").casefold() for item in custom_items):
        reasons.append("macro dependency")
    elif other_deps:
        reasons.append("external dependency")

    if unsupported_tools:
        if len(unsupported_tools) <= 2:
            joined = ", ".join(unsupported_tools)
            reasons.append(joined if reasons else f"unsupported: {joined}")
        else:
            reasons.append(f"{len(unsupported_tools)} unsupported tools")

    if not reasons:
        reasons.append("unsupported workflow pattern")
    return ", ".join(reasons)


def _summarize_portfolio(
    run: Run,
    capacity: CapacityPortfolioEstimate | None = None,
    source_capacity: list[TargetCapacityResult] | None = None,
    business_domain: str = "",
) -> PortfolioSummary:
    filtered_assessments = _domain_assessments(run, business_domain)
    if run.result is None or not filtered_assessments:
        return PortfolioSummary(
            total=0,
            total_tools=0,
            total_connections=0,
            avg_complexity=0.0,
            total_effort=0.0,
            native_ready=0,
            clean_native=0,
            native_with_findings=0,
            ready_pct=0,
            manual_rework=0,
            custom_build_reason="",
            high_complexity=0,
            total_findings=0,
            total_dependencies=0,
            total_endpoints=0,
            by_target=[],
            by_wave=[],
            complexity_bars=[("Low", 0, "ok"), ("Medium", 0, "warn"), ("High", 0, "err")],
            top_workflow=None,
            projected_sku="Not available",
            capacity_context="Complete an assessment first",
        )
    assessments = filtered_assessments
    total = len(assessments)
    total_tools = sum(a.tool_count for a in assessments)
    total_connections = sum(a.connection_count for a in assessments)
    avg_complexity = round(sum(a.complexity_score for a in assessments) / total, 1)
    total_effort = round(sum(a.estimated_effort_days for a in assessments), 1)
    manual_rework = sum(1 for a in assessments if a.recommended_target == "Manual rework")
    native_ready = total - manual_rework
    native_with_findings = sum(
        1 for a in assessments if a.recommended_target != "Manual rework" and a.unsupported_tools
    )
    clean_native = native_ready - native_with_findings
    ready_pct = round((native_ready / total) * 100) if total else 0
    custom_build_reason = _summarize_custom_build_reason(assessments)
    high_complexity = sum(1 for a in assessments if a.complexity_band in {"High", "Critical"})
    total_findings = run.result.failed_count + sum(len(a.unsupported_tools) for a in assessments)
    total_dependencies = sum(len(a.dependencies) for a in assessments)
    total_endpoints = sum(len(a.data_sources) for a in assessments)

    target_counts = Counter(a.recommended_target for a in assessments)
    wave_counts: Counter[str] = Counter()
    wave_effort: defaultdict[str, float] = defaultdict(float)
    grouped_complexity: Counter[str] = Counter()
    for a in assessments:
        wave_counts[a.migration_wave] += 1
        wave_effort[a.migration_wave] += a.estimated_effort_days
        grouped_complexity["High" if a.complexity_band == "Critical" else a.complexity_band] += 1

    by_wave = sorted(
        [(wave_display(w), wave_counts[w], round(wave_effort[w], 1)) for w in wave_counts],
        key=lambda item: (
            next((_WAVE_ORDER[k] for k, lbl in _WAVE_LABEL_MAP.items() if lbl == item[0]), 99),
            item[0],
        ),
    )
    top_idx, top_wf = max(enumerate(assessments), key=lambda pair: pair[1].complexity_score)
    source_estimate = source_capacity[0] if source_capacity else None
    source_recommendation = (
        next(
            (
                item
                for item in source_estimate.recommendations
                if item.scenario == "Balance"
            ),
            source_estimate.recommendations[0] if source_estimate.recommendations else None,
        )
        if source_estimate is not None
        else None
    )
    projected_sku = (
        source_recommendation.recommended_tier
        if source_recommendation is not None
        else _projected_sku(capacity)
    )
    if source_estimate is not None:
        observed = float(
            source_estimate.summary_metrics.get("observed_spark_cu_hours", 0)
        )
        capacity_context = (
            f"Balanced · {observed:.1f} observed Spark CU-h · source telemetry"
        )
    elif capacity is not None:
        suffix = " · Default schedule/rows" if capacity.status == "inputs_required" else ""
        if capacity.settings.spark_billing_mode == "autoscale":
            suffix += " · Spark Autoscale"
        capacity_context = f"Balanced · {capacity.monthly_cu_hours:.1f} CU-h/mo{suffix}"
    else:
        capacity_context = "Smoothed Minimum concurrency scenario"

    return PortfolioSummary(
        total=total,
        total_tools=total_tools,
        total_connections=total_connections,
        avg_complexity=avg_complexity,
        total_effort=total_effort,
        native_ready=native_ready,
        clean_native=clean_native,
        native_with_findings=native_with_findings,
        ready_pct=ready_pct,
        manual_rework=manual_rework,
        custom_build_reason=custom_build_reason,
        high_complexity=high_complexity,
        total_findings=total_findings,
        total_dependencies=total_dependencies,
        total_endpoints=total_endpoints,
        by_target=target_counts.most_common(),
        by_wave=by_wave,
        complexity_bars=[
            ("Low", grouped_complexity["Low"], "ok"),
            ("Medium", grouped_complexity["Medium"], "warn"),
            ("High", grouped_complexity["High"], "err"),
        ],
        top_workflow=(top_idx, top_wf),
        projected_sku=projected_sku,
        capacity_context=capacity_context,
    )


def _resolve_active_run(service: RunService, run_id: str | None) -> Run | None:
    if run_id:
        try:
            return service.get_run(run_id)
        except KeyError:
            return None
    runs, _ = service.list_runs(limit=10, offset=0)
    for item in runs:
        if item.status == "completed":
            return service.get_run(item.id)
    if runs:
        return service.get_run(runs[0].id)
    return None


def _recent_runs(
    service: RunService,
    *,
    active_run: Run | None = None,
    limit: int = 50,
) -> list[RunStatus]:
    runs, _ = service.list_runs(limit=limit, offset=0)
    if active_run is not None and not any(item.id == active_run.id for item in runs):
        runs.append(
            RunStatus(
                id=active_run.id,
                snapshot_id=active_run.snapshot_id,
                status=active_run.status,
                processed=active_run.processed,
                total=active_run.total,
                cache_hits=active_run.cache_hits,
                assessment_type=active_run.assessment_type,
                error=active_run.error,
                timings=active_run.timings,
            )
        )
    return runs


def _business_domain_options(run: Run | None) -> list[str]:
    if run is None or run.result is None:
        return []
    return sorted(
        {item.business_domain or "Unassigned" for item in run.result.assessments},
        key=str.casefold,
    )


def _normalize_business_domain(run: Run | None, business_domain: str) -> str:
    if not business_domain:
        return ""
    return business_domain if business_domain in _business_domain_options(run) else ""


def _domain_assessments(
    run: Run | None,
    business_domain: str,
) -> list[WorkflowAssessmentResponse]:
    if run is None or run.result is None:
        return []
    if not business_domain:
        return list(run.result.assessments)
    return [
        item
        for item in run.result.assessments
        if (item.business_domain or "Unassigned") == business_domain
    ]


def create_ui_router(
    *,
    get_run_service: Callable[[], RunService],
    notify_worker: Callable[[], None],
    get_target_registry: Callable[[], TargetPlatformRegistry],
    dispatch_github: Callable[[str, GitHubDeploymentSelection], GitHubDeploymentResult],
    dispatch_gitlab: Callable[[str, GitLabDeploymentSelection], GitLabDeploymentResult],
) -> APIRouter:
    """Create the server-rendered Jinja2 + HTMX UI router."""
    router = APIRouter(tags=["ui"], include_in_schema=False)

    def _require_ui_feature(key: FeatureKey) -> None:
        if not get_run_service().feature_flags().is_enabled(key):
            raise HTTPException(
                status_code=403,
                detail=f"{feature_name(key)} is disabled by an administrator",
            )

    def _feature_rows(service: RunService) -> list[dict[str, object]]:
        flags = service.feature_flags()
        return [
            {
                "key": feature.key,
                "name": feature.name,
                "description": feature.description,
                "impact": feature.impact,
                "enabled": flags.is_enabled(feature.key),
            }
            for feature in FEATURE_DEFINITIONS
        ]

    def _base_context(
        request: Request,
        *,
        active_tab: str,
        initial_partial: str,
        active_run: Run | None = None,
        business_domain: str = "",
    ) -> dict[str, object]:
        settings = Settings.from_environment()
        service = get_run_service()
        runs = _recent_runs(service, active_run=active_run)
        feature_flags = service.feature_flags()
        normalized_domain = _normalize_business_domain(active_run, business_domain)
        return {
            "request": request,
            "version": __version__,
            "csrf_token": getattr(request.app.state, "csrf_token", ""),
            "deployment_mode": settings.deployment_mode,
            "allow_local_filesystem": settings.allow_local_filesystem,
            "feature_flags": feature_flags,
            "active_tab": active_tab,
            "initial_partial": initial_partial,
            "runs": runs,
            "active_run_id": active_run.id if active_run else "",
            "run": active_run,
            "business_domains": _business_domain_options(active_run),
            "active_business_domain": normalized_domain,
            "snapshot": None,
            "assignment_items": [],
            "error": None,
            "local_path": "",
            "sharepoint_url": "",
            "intake_method": "files",
            **_intake_source_context(service, "alteryx"),
        }

    def _portfolio_context(
        service: RunService,
        feature_flags: FeatureFlags,
        run: Run | None,
        business_domain: str = "",
    ) -> dict[str, object]:
        completed = run is not None and run.status == "completed"
        cap = (
            _safe_capacity(service, run, business_domain)
            if feature_flags.capacity_planning
            else None
        )
        source_capacity = (
            _safe_source_capacity(service, run, business_domain)
            if feature_flags.capacity_planning
            else []
        )
        source_gen = service.supports_generation(run.id) if (run and completed) else False
        tech_supported = (
            feature_flags.technical_details and service.supports_technical_details(run.id)
            if (run and completed)
            else False
        )
        summary = (
            _summarize_portfolio(run, cap, source_capacity, business_domain)
            if run
            else None
        )
        assessments = _domain_assessments(run, business_domain) if run else []
        connector_readiness = summarize_connector_readiness(
            assessments, wave_label_fn=wave_display
        )
        decision_brief = None
        scorecard: tuple[object, ...] = ()
        if summary is not None and run is not None and run.result is not None:
            decision_brief, scorecard, _assigned, _owner_pct = build_leadership_governance(
                assessments,
                native_ready=summary.native_ready,
                native_with_findings=summary.native_with_findings,
                ready_pct=summary.ready_pct,
                manual_rework=summary.manual_rework,
                high_complexity=summary.high_complexity,
                failed_count=run.result.failed_count,
                projected_sku=summary.projected_sku,
                has_capacity=bool(cap or source_capacity),
                source_generation_supported=source_gen,
                connector_readiness=connector_readiness,
                capacity_enabled=feature_flags.capacity_planning,
                migration_plan_enabled=feature_flags.migration_plan,
            )
        return {
            "summary": summary,
            "capacity": cap,
            "source_capacity": source_capacity,
            "source_generation_supported": source_gen,
            "generation_supported": feature_flags.fabric_deployment and source_gen,
            "technical_details_supported": tech_supported,
            "connector_readiness": connector_readiness,
            "decision_brief": decision_brief,
            "scorecard": scorecard,
        }

    def _render_intake(
        request: Request,
        service: RunService,
        *,
        source_family: str = "alteryx",
        snapshot: SnapshotPreview | None = None,
        assignment_items: list[WorkflowAssignment] | None = None,
        error: str | None = None,
        local_path: str = "",
        sharepoint_url: str = "",
        intake_method: Literal["files", "sharepoint"] = "files",
    ) -> HTMLResponse:
        settings = Settings.from_environment()
        return templates.TemplateResponse(
            request,
            "partials/intake.html",
            {
                "allow_local_filesystem": settings.allow_local_filesystem,
                "runs": _recent_runs(service),
                "snapshot": snapshot,
                "assignment_items": assignment_items or [],
                "error": error,
                "local_path": local_path,
                "sharepoint_url": sharepoint_url,
                "intake_method": intake_method,
                **_intake_source_context(service, source_family),
            },
        )

    @router.get("/", response_class=HTMLResponse)
    def ui_home(
        request: Request,
        run_id: str | None = None,
        business_domain: str = "",
    ) -> HTMLResponse:
        service = get_run_service()
        feature_flags = service.feature_flags()
        active_run = _resolve_active_run(service, run_id) if run_id else None
        if active_run is not None:
            business_domain = _normalize_business_domain(active_run, business_domain)
            ctx = _base_context(
                request,
                active_tab="portfolio",
                initial_partial="partials/portfolio.html",
                active_run=active_run,
                business_domain=business_domain,
            )
            ctx.update(_portfolio_context(service, feature_flags, active_run, business_domain))
        else:
            ctx = _base_context(
                request,
                active_tab="intake",
                initial_partial="partials/intake.html",
                active_run=_resolve_active_run(service, None),
                business_domain=business_domain,
            )
        response = templates.TemplateResponse(request, "base.html", ctx)
        response.headers["Cache-Control"] = "no-store"
        return response

    def _admin_features_context(
        request: Request,
        service: RunService,
        *,
        org_pricing: PricingDiscountProfile | None = None,
        pricing_saved: bool = False,
        pricing_reset: bool = False,
        pricing_error: str | None = None,
    ) -> dict[str, object]:
        return {
            "version": __version__,
            "csrf_token": getattr(request.app.state, "csrf_token", ""),
            "feature_rows": _feature_rows(service),
            "active_pricing": service.active_pricing_profile(),
            "org_pricing": (
                org_pricing if org_pricing is not None else service.org_pricing_profile()
            ),
            "has_custom_org_pricing": service.has_custom_org_pricing(),
            "org_pricing_enabled": service.feature_flags().org_pricing_discounts,
            "org_pricing_providers": [
                provider.info() for provider in service.pricing_registry.org_providers()
            ],
            "pricing_saved": pricing_saved,
            "pricing_reset": pricing_reset,
            "pricing_error": pricing_error,
        }

    @router.get("/ui/admin/features", response_class=HTMLResponse)
    def ui_feature_admin(
        request: Request,
        pricing_saved: bool = False,
        pricing_reset: bool = False,
        pricing_error: str | None = None,
    ) -> HTMLResponse:
        service = get_run_service()
        response = templates.TemplateResponse(
            request,
            "admin_base.html",
            _admin_features_context(
                request,
                service,
                pricing_saved=pricing_saved,
                pricing_reset=pricing_reset,
                pricing_error=pricing_error,
            ),
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.post("/ui/admin/features")
    async def ui_update_features(request: Request) -> Response:
        form = await request.form()
        flags = FeatureFlags.model_validate(
            {
                feature.key: str(form.get(feature.key, "")).casefold()
                in {"1", "true", "yes", "on"}
                for feature in FEATURE_DEFINITIONS
            }
        )
        get_run_service().update_feature_flags(flags)
        return Response(status_code=204, headers={"HX-Redirect": "/ui/admin/features"})

    @router.post("/ui/admin/pricing")
    async def ui_update_org_pricing(request: Request) -> Response:
        service = get_run_service()
        form = await request.form()
        current = service.org_pricing_profile()
        try:
            display_name = str(form.get("display_name") or "").strip() or current.display_name
            pricing_basis = str(form.get("pricing_basis") or "").strip() or current.pricing_basis
            fabric_payg_cu = float(str(form.get("fabric_payg_cu_month_usd") or "").strip())
            fabric_1y_cu = float(str(form.get("fabric_1y_cu_month_usd") or "").strip())
            dbu_pct = float(str(form.get("dbu_discount_pct") or "0").strip())
            vm_payg_pct = float(str(form.get("vm_payg_discount_pct") or "0").strip())
            vm_ri_pct = float(str(form.get("vm_ri_discount_pct") or "0").strip())
            if fabric_payg_cu < 0 or fabric_1y_cu < 0:
                raise ValueError("Fabric CU monthly rates must be zero or positive.")
            for label, pct in (
                ("DBU discount", dbu_pct),
                ("VM PAYG discount", vm_payg_pct),
                ("VM 1Y/3Y RI discount", vm_ri_pct),
            ):
                if not 0 <= pct <= 100:
                    raise ValueError(f"{label} must be between 0 and 100%.")
            updated = current.model_copy(
                update={
                    "display_name": display_name[:128],
                    "pricing_basis": pricing_basis[:64],
                    "is_org_discount": True,
                    "fabric_payg_cu_month_usd": round(fabric_payg_cu, 4),
                    "fabric_1y_cu_month_usd": round(fabric_1y_cu, 4),
                    "dbu_discount": round(dbu_pct / 100.0, 6),
                    "vm_payg_discount": round(vm_payg_pct / 100.0, 6),
                    "vm_ri_discount": round(vm_ri_pct / 100.0, 6),
                }
            )
            service.update_org_pricing_profile(updated)
        except ValueError as error:
            return templates.TemplateResponse(
                request,
                "admin_base.html",
                _admin_features_context(
                    request,
                    service,
                    org_pricing=current,
                    pricing_error=str(error),
                ),
                status_code=422,
            )
        return Response(
            status_code=204,
            headers={"HX-Redirect": "/ui/admin/features?pricing_saved=true"},
        )

    @router.post("/ui/admin/pricing/reset")
    def ui_reset_org_pricing() -> Response:
        get_run_service().reset_org_pricing_profile()
        return Response(
            status_code=204,
            headers={"HX-Redirect": "/ui/admin/features?pricing_reset=true"},
        )

    @router.get("/ui/intake", response_class=HTMLResponse)
    def ui_intake(request: Request) -> HTMLResponse:
        return _render_intake(request, get_run_service())

    @router.post("/ui/intake/local", response_class=HTMLResponse)
    def ui_intake_local(
        request: Request,
        path: Annotated[str, Form()],
        source_family: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        settings = Settings.from_environment()
        service = get_run_service()
        error: str | None = None
        snapshot: SnapshotPreview | None = None
        assignment_items: list[WorkflowAssignment] = []
        cleaned = path.strip()
        if not settings.allow_local_filesystem:
            error = "Local filesystem access is disabled in server mode."
        elif cleaned.startswith(("\\\\", "//")):
            error = "UNC paths are not accepted."
        else:
            try:
                snapshot = service.preview(Path(cleaned))
                _validate_source_family(snapshot, source_family, service)
                assignment_items = service.assignment_items(snapshot.snapshot_id)
            except (InputRejectedError, ValueError, OSError) as exc:
                snapshot = None
                assignment_items = []
                error = str(exc)
        return _render_intake(
            request,
            service,
            source_family=source_family,
            snapshot=snapshot,
            assignment_items=assignment_items,
            error=error,
            local_path=cleaned,
        )

    @router.post("/ui/intake/upload", response_class=HTMLResponse)
    async def ui_intake_upload(
        request: Request,
        files: Annotated[list[UploadFile], File()],
        source_family: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        service = get_run_service()
        error: str | None = None
        snapshot: SnapshotPreview | None = None
        assignment_items: list[WorkflowAssignment] = []
        try:
            with tempfile.TemporaryDirectory(prefix="accelerator-ui-upload-") as directory:
                sandbox = Path(directory)
                staged = await stage_uploads(files, sandbox)
                preview_target = _uploaded_preview_target(staged, sandbox)
                snapshot = await run_in_threadpool(service.preview, preview_target)
                _validate_source_family(snapshot, source_family, service)
                assignment_items = await run_in_threadpool(
                    service.assignment_items, snapshot.snapshot_id
                )
        except (HTTPException, InputRejectedError, ValueError, OSError) as exc:
            snapshot = None
            assignment_items = []
            error = str(exc.detail if isinstance(exc, HTTPException) else exc)
        return _render_intake(
            request,
            service,
            source_family=source_family,
            snapshot=snapshot,
            assignment_items=assignment_items,
            error=error,
        )

    @router.post("/ui/intake/sharepoint", response_class=HTMLResponse)
    async def ui_intake_sharepoint(
        request: Request,
        folder_url: Annotated[str, Form()],
        source_family: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        _require_ui_feature("sharepoint_folder_intake")
        service = get_run_service()
        error: str | None = None
        snapshot: SnapshotPreview | None = None
        assignment_items: list[WorkflowAssignment] = []
        cleaned_url = folder_url.strip()
        try:
            with tempfile.TemporaryDirectory(prefix="accelerator-ui-sharepoint-") as directory:
                sandbox = Path(directory)
                staged = await run_in_threadpool(
                    stage_sharepoint_folder, cleaned_url, sandbox
                )
                preview_target = _uploaded_preview_target(staged, sandbox)
                snapshot = await run_in_threadpool(service.preview, preview_target)
                _validate_source_family(snapshot, source_family, service)
                assignment_items = await run_in_threadpool(
                    service.assignment_items, snapshot.snapshot_id
                )
        except (InputRejectedError, SharePointIntakeError, ValueError, OSError) as exc:
            snapshot = None
            assignment_items = []
            error = str(exc)
        return _render_intake(
            request,
            service,
            source_family=source_family,
            snapshot=snapshot,
            assignment_items=assignment_items,
            error=error,
            sharepoint_url=cleaned_url,
            intake_method="sharepoint",
        )

    @router.post("/ui/runs/start", response_class=HTMLResponse)
    async def ui_start_run(request: Request) -> HTMLResponse:
        service = get_run_service()
        form = await request.form(max_fields=20000)
        snapshot_id = str(form.get("snapshot_id", "")).strip()
        source_family = str(form.get("source_family", "")).strip() or "alteryx"
        assignment_count = int(str(form.get("assignment_count", "0") or "0"))
        domains: dict[str, str] = {}
        owners: dict[str, str] = {}
        for index in range(assignment_count):
            key = str(form.get(f"assignment_key_{index}", "")).strip()
            if not key:
                continue
            domain = str(form.get(f"business_domain_{index}", "")).strip()
            owner = str(form.get(f"business_owner_{index}", "")).strip()
            if domain:
                domains[key] = domain
            if owner:
                owners[key] = owner
        try:
            created = await run_in_threadpool(
                service.create_run, snapshot_id, domains, owners
            )
        except (KeyError, ValueError, InputRejectedError, OSError) as exc:
            snapshot = None
            assignment_items: list[WorkflowAssignment] = []
            try:
                snapshot = service.snapshot_preview(snapshot_id)
                assignment_items = await run_in_threadpool(
                    service.assignment_items, snapshot_id
                )
            except (KeyError, ValueError, OSError):
                pass
            return _render_intake(
                request,
                service,
                source_family=source_family,
                snapshot=snapshot,
                assignment_items=assignment_items,
                error=str(exc),
            )
        notify_worker()
        return templates.TemplateResponse(
            request,
            "partials/run_progress.html",
            {"run": created},
        )

    @router.get("/ui/runs/{identity}/progress", response_class=HTMLResponse)
    def ui_run_progress(request: Request, identity: str) -> HTMLResponse:
        service = get_run_service()
        run = service.get_run(identity)
        if run is None:
            raise HTTPException(status_code=404, detail="Assessment run not found")
        if run.status == "completed":
            feature_flags = service.feature_flags()
            return templates.TemplateResponse(
                request,
                "partials/portfolio.html",
                {
                    "run": run,
                    **_portfolio_context(service, feature_flags, run),
                    "feature_flags": feature_flags,
                    "oob_runs": _recent_runs(service),
                    "oob_domains": _business_domain_options(run),
                    "active_business_domain": "",
                },
            )
        return templates.TemplateResponse(
            request,
            "partials/run_progress.html",
            {"run": run},
        )

    @router.post("/ui/runs/{identity}/cancel", response_class=HTMLResponse)
    def ui_cancel_run(request: Request, identity: str) -> HTMLResponse:
        service = get_run_service()
        run = service.cancel(identity)
        if run is None:
            raise HTTPException(status_code=404, detail="Assessment run not found")
        return templates.TemplateResponse(
            request,
            "partials/run_progress.html",
            {"run": run},
        )

    @router.get("/ui/portfolio", response_class=HTMLResponse)
    def ui_portfolio(
        request: Request,
        run_id: str | None = None,
        business_domain: str = "",
    ) -> HTMLResponse:
        service = get_run_service()
        feature_flags = service.feature_flags()
        run = _resolve_active_run(service, run_id)
        business_domain = _normalize_business_domain(run, business_domain)
        return templates.TemplateResponse(
            request,
            "partials/portfolio.html",
            {
                "run": run,
                **_portfolio_context(service, feature_flags, run, business_domain),
                "feature_flags": feature_flags,
                "oob_runs": _recent_runs(service, active_run=run),
                "business_domains": _business_domain_options(run),
                "oob_domains": _business_domain_options(run),
                "active_business_domain": business_domain,
            },
        )

    @router.get("/ui/plan", response_class=HTMLResponse)
    def ui_plan(
        request: Request,
        run_id: str | None = None,
        wave: str = "",
        q: str = "",
        target: str = "",
        complexity: str = "",
        business_domain: str = "",
    ) -> HTMLResponse:
        _require_ui_feature("migration_plan")
        service = get_run_service()
        run = _resolve_active_run(service, run_id)
        business_domain = _normalize_business_domain(run, business_domain)
        assessments = _domain_assessments(run, business_domain)
        waves = _summarize_waves(assessments)
        total_effort = round(sum(a.estimated_effort_days for a in assessments), 1)
        target_options = sorted({a.recommended_target for a in assessments})
        complexity_options = sorted({a.complexity_band for a in assessments})
        query = q.strip().casefold()
        filtered = [
            (idx, wf)
            for idx, wf in enumerate(assessments)
            if (not wave or wf.migration_wave == wave)
            and (not target or wf.recommended_target == target)
            and (not complexity or wf.complexity_band == complexity)
            and (
                not query
                or query
                in f"{wf.path} {wf.recommended_target} {wf.recommendation_reason}".casefold()
            )
        ]
        return templates.TemplateResponse(
            request,
            "partials/migration_plan.html",
            {
                "run": run,
                "waves": waves,
                "total_effort": total_effort,
                "selected_wave": wave,
                "q": q,
                "target": target,
                "complexity": complexity,
                "target_options": target_options,
                "complexity_options": complexity_options,
                "workflows": filtered,
                "technical_details_supported": (
                    service.feature_flags().technical_details
                    and service.supports_technical_details(run.id)
                    if run and run.status == "completed"
                    else False
                ),
                "feature_flags": service.feature_flags(),
                "business_domain": business_domain,
            },
        )

    @router.get("/ui/workflows", response_class=HTMLResponse)
    def ui_workflows(
        request: Request,
        run_id: str | None = None,
        q: str = "",
        wave: str = "",
        target: str = "",
        business_domain: str = "",
    ) -> HTMLResponse:
        service = get_run_service()
        run = _resolve_active_run(service, run_id)
        business_domain = _normalize_business_domain(run, business_domain)
        filtered: list[tuple[int, object]] = []
        wave_options: list[str] = []
        target_options: list[str] = []
        if run and run.result:
            wave_options = sorted({a.migration_wave for a in run.result.assessments})
            target_options = sorted({a.recommended_target for a in run.result.assessments})
            query = q.strip().casefold()
            for idx, wf in enumerate(run.result.assessments):
                if business_domain and (wf.business_domain or "Unassigned") != business_domain:
                    continue
                if wave and wf.migration_wave != wave:
                    continue
                if target and wf.recommended_target != target:
                    continue
                if query:
                    haystack = " ".join(
                        [wf.path, wf.recommended_target, *[t.name for t in wf.tools]]
                    ).casefold()
                    if query not in haystack:
                        continue
                filtered.append((idx, wf))
        return templates.TemplateResponse(
            request,
            "partials/workflows.html",
            {
                "run": run,
                "workflows": filtered,
                "q": q,
                "wave": wave,
                "target": target,
                "wave_options": wave_options,
                "target_options": target_options,
                "business_domain": business_domain,
                "feature_flags": service.feature_flags(),
            },
        )

    @router.get(
        "/ui/runs/{identity}/workflows/{workflow_index}/drawer",
        response_class=HTMLResponse,
    )
    def ui_workflow_drawer(
        request: Request,
        identity: str,
        workflow_index: int,
        tab: Annotated[
            Literal["summary", "source", "fabric", "risk", "validation", "deployment"],
            Query(),
        ] = "summary",
    ) -> HTMLResponse:
        service = get_run_service()
        run = service.get_run(identity)
        if run is None or run.result is None:
            raise HTTPException(status_code=404, detail="Completed assessment run not found")
        if workflow_index < 0 or workflow_index >= len(run.result.assessments):
            raise HTTPException(status_code=404, detail="Workflow index out of range")
        wf = run.result.assessments[workflow_index]
        feature_flags = service.feature_flags()
        technical_details_supported = (
            feature_flags.technical_details
            and service.supports_technical_details(identity)
        )
        generation_supported = service.supports_generation(identity)
        deployment_supported = (
            feature_flags.fabric_deployment and generation_supported
        )
        source_design = service.source_fabric_design(identity, workflow_index)
        drawer_tabs = [("summary", "Summary")]
        if technical_details_supported:
            drawer_tabs.append(("source", "Source Workflow"))
        if generation_supported or source_design is not None:
            drawer_tabs.append(("fabric", "Fabric Design"))
        drawer_tabs.extend(
            [
                ("risk", "Risk Assessment"),
                ("validation", "Validation"),
            ]
        )
        if deployment_supported:
            drawer_tabs.append(("deployment", "Fabric Deployment"))
        allowed_tabs = {key for key, _label in drawer_tabs}
        if tab not in allowed_tabs:
            tab = "summary"
        evidence: WorkflowEvidence | None = None
        svg_markup = ""
        if technical_details_supported and tab in {"source", "risk"}:
            try:
                ev_response = service.evidence(identity, workflow_index)
                if ev_response.workflows:
                    evidence = ev_response.workflows[0]
                    if tab == "source":
                        svg_markup = render_workflow_svg(evidence)
            except (KeyError, OSError, ValueError):
                evidence = None
                svg_markup = '<div class="empty-inline">Workflow graph evidence unavailable.</div>'
        shape = compute_graph_shape(evidence)
        executable_stages: list[dict[str, str]] = []
        if evidence is not None:
            for node in evidence.nodes:
                if (
                    node.disabled
                    or node.support == "neutral"
                    or "container" in node.name.casefold()
                ):
                    continue
                target_lbl, _ = support_metadata(node.support)
                executable_stages.append(
                    {
                        "id": node.id,
                        "name": node.name,
                        "support": node.support,
                        "target": target_lbl,
                    }
                )
        mapping_bars = _tool_mapping_bars([wf])
        design_mappings = [
            {
                "name": t.name,
                "count": t.count,
                "support": t.support,
                "target": support_metadata(t.support)[0],
                "mapping": support_metadata(t.support)[1],
            }
            for t in wf.tools
        ]
        risk = {
            "performance": _review_priority(max(wf.tool_count, shape.depth), 20, 50),
            "operational": _review_priority(
                len(wf.dependencies) + shape.branches + shape.containers, 1, 8
            ),
            "compatibility": _review_priority(len(wf.unsupported_tools), 1, 5),
        }
        return templates.TemplateResponse(
            request,
            "partials/workflow_drawer.html",
            {
                "run": run,
                "wf": wf,
                "workflow_index": workflow_index,
                "tab": tab,
                "drawer_tabs": drawer_tabs,
                "source_design": source_design,
                "evidence": evidence,
                "svg_markup": svg_markup,
                "shape": shape,
                "executable_stages": executable_stages,
                "mapping_bars": mapping_bars,
                "design_mappings": design_mappings,
                "risk": risk,
                "feature_flags": feature_flags,
            },
        )

    @router.get("/ui/technical", response_class=HTMLResponse)
    def ui_technical(
        request: Request,
        run_id: str | None = None,
        register: Annotated[
            Literal["tools", "expressions", "endpoints", "dependencies", "findings", "connections"],
            Query(),
        ] = "tools",
        q: str = "",
        workflow: str = "",
        page: Annotated[int, Query(ge=0)] = 0,
    ) -> HTMLResponse:
        _require_ui_feature("technical_details")
        service = get_run_service()
        run = _resolve_active_run(service, run_id)
        if (
            run
            and run.status == "completed"
            and not service.supports_technical_details(run.id)
        ):
            return templates.TemplateResponse(
                request,
                "partials/technical_unavailable.html",
                {"run": run},
            )
        assessments = run.result.assessments if (run and run.result) else []
        workflow_names = [a.path for a in assessments]
        tech_kpis = {
            "workflows": len(assessments),
            "tools": sum(a.tool_count for a in assessments),
            "connections": sum(a.connection_count for a in assessments),
            "dependencies": sum(len(a.dependencies) for a in assessments),
            "endpoints": sum(len(a.data_sources) for a in assessments),
            "findings": (run.result.failed_count if (run and run.result) else 0)
            + sum(len(a.unsupported_tools) for a in assessments),
        }
        mapping_bars = _tool_mapping_bars(assessments)

        ev_data: EvidenceResponse | None = None
        if run and run.status == "completed" and register in {
            "tools",
            "expressions",
            "findings",
            "connections",
        }:
            try:
                ev_data = service.evidence(run.id, None)
            except (KeyError, OSError, ValueError):
                ev_data = None

        columns: list[str]
        all_rows: list[list[str]] = []
        if register == "tools":
            columns = ["Workflow", "Tool ID", "Tool", "Mapping", "Fabric Target", "Disabled"]
            if ev_data:
                for ev_wf in ev_data.workflows:
                    for node in ev_wf.nodes:
                        target_lbl, map_lbl = support_metadata(node.support)
                        all_rows.append(
                            [
                                ev_wf.workflow_path,
                                node.id,
                                node.name,
                                map_lbl,
                                target_lbl,
                                "Yes" if node.disabled else "No",
                            ]
                        )
            else:
                for wf in assessments:
                    for t in wf.tools:
                        target_lbl, map_lbl = support_metadata(t.support)
                        all_rows.append(
                            [wf.path, "—", f"{t.name} (x{t.count})", map_lbl, target_lbl, "No"]
                        )
        elif register == "expressions":
            columns = ["Workflow", "Tool ID", "Tool", "Source Expression", "Mapping Guidance"]
            if ev_data:
                for ev_wf in ev_data.workflows:
                    for node in ev_wf.nodes:
                        _, map_lbl = support_metadata(node.support)
                        for expr in node.expressions:
                            all_rows.append(
                                [ev_wf.workflow_path, node.id, node.name, expr, map_lbl]
                            )
        elif register == "endpoints":
            columns = ["Workflow", "Direction", "Platform", "Location"]
            for wf in assessments:
                for ep in wf.data_sources:
                    all_rows.append([wf.path, "Referenced endpoint", wf.source_product, ep])
        elif register == "dependencies":
            columns = ["Workflow", "Type", "Reference"]
            for wf in assessments:
                for dep in wf.dependencies:
                    dep_type = (
                        "Macro reference" if dep.lower().endswith(".yxmc") else "Dependency"
                    )
                    all_rows.append([wf.path, dep_type, dep])
        elif register == "findings":
            columns = ["Workflow", "Tool / Source", "Severity", "Evidence / Action"]
            if run and run.result:
                for failure in run.result.failures:
                    all_rows.append(["Parse failure", "Parser", "High", failure])
            for wf in assessments:
                for u in wf.unsupported_tools:
                    tool_label = u.strip() or "Unrecognized / macro node"
                    all_rows.append(
                        [
                            wf.path,
                            tool_label,
                            "High",
                            f"{tool_label}: requires tool review or custom build",
                        ]
                    )
            if ev_data:
                for ev_wf in ev_data.workflows:
                    for finding in ev_wf.findings:
                        all_rows.append([ev_wf.workflow_path, "Workflow", "Medium", finding])
        else:
            columns = ["Workflow", "From Tool", "From Anchor", "To Tool", "To Anchor"]
            if ev_data:
                for ev_wf in ev_data.workflows:
                    for edge in ev_wf.edges:
                        all_rows.append(
                            [
                                ev_wf.workflow_path,
                                edge.source,
                                edge.source_anchor,
                                edge.target,
                                edge.target_anchor,
                            ]
                        )

        query = q.strip().casefold()
        wf_filter = workflow.strip()
        filtered_rows = [
            row
            for row in all_rows
            if (not wf_filter or row[0] == wf_filter)
            and (not query or query in " ".join(row).casefold())
        ]
        page_size = 50
        total_rows = len(filtered_rows)
        total_pages = max(1, (total_rows + page_size - 1) // page_size)
        safe_page = min(page, total_pages - 1)
        start = safe_page * page_size
        return templates.TemplateResponse(
            request,
            "partials/technical.html",
            {
                "run": run,
                "register": register,
                "q": q,
                "workflow_filter": wf_filter,
                "workflow_names": workflow_names,
                "tech_kpis": tech_kpis,
                "mapping_bars": mapping_bars,
                "columns": columns,
                "rows": filtered_rows[start : start + page_size],
                "total_rows": total_rows,
                "page": safe_page,
                "total_pages": total_pages,
            },
        )

    @router.get("/ui/capacity", response_class=HTMLResponse)
    def ui_capacity(
        request: Request,
        run_id: str | None = None,
        business_domain: str = "",
    ) -> HTMLResponse:
        _require_ui_feature("capacity_planning")
        service = get_run_service()
        run = _resolve_active_run(service, run_id)
        business_domain = _normalize_business_domain(run, business_domain)
        estimate: CapacityPortfolioEstimate | None = None
        source_estimates = _safe_source_capacity(service, run, business_domain)
        error: str | None = None
        if run and run.status == "completed" and not source_estimates:
            try:
                estimate = service.get_capacity(run.id, business_domain)
            except (KeyError, ValueError) as exc:
                error = str(exc)
        return templates.TemplateResponse(
            request,
            "partials/capacity.html",
            {
                "run": run,
                "estimate": estimate,
                "source_estimates": source_estimates,
                "projected_sku": _projected_sku(estimate),
                "error": error,
                "saved_notice": None,
                "business_domain": business_domain,
            },
        )

    @router.post("/ui/capacity", response_class=HTMLResponse)
    async def ui_update_capacity(request: Request) -> HTMLResponse:
        _require_ui_feature("capacity_planning")
        form = await request.form()
        run_id = str(form.get("run_id", "")).strip()
        business_domain = str(form.get("business_domain", "")).strip()
        service = get_run_service()
        run = service.get_run(run_id)
        estimate: CapacityPortfolioEstimate | None = None
        source_estimates = _safe_source_capacity(service, run, business_domain)
        error: str | None = None
        saved_notice: str | None = None
        if run is not None and not source_estimates:
            try:
                current = service.get_capacity(run.id, business_domain)
                users = max(0, int(str(form.get("active_users_per_day", "1") or "0")))
                days = int(str(form.get("days_per_month", current.settings.days_per_month)))
                util = float(
                    str(form.get("target_utilization", current.settings.target_utilization))
                )
                burst = int(
                    str(form.get("burst_window_minutes", current.settings.burst_window_minutes))
                )
                peak_overlap = float(
                    str(
                        form.get(
                            "peak_concurrency_percent",
                            current.settings.peak_concurrency_percent,
                        )
                    )
                )
                billing_raw = str(
                    form.get("spark_billing_mode", current.settings.spark_billing_mode)
                )
                billing: Literal["capacity", "autoscale"] = (
                    "autoscale" if billing_raw == "autoscale" else "capacity"
                )
                updated_settings = CapacitySettings(
                    **{
                        **current.settings.model_dump(),
                        "days_per_month": days,
                        "target_utilization": util,
                        "active_users_per_day": users,
                        "peak_concurrent_users": users,
                        "burst_window_minutes": burst,
                        "peak_concurrency_percent": peak_overlap,
                        "spark_billing_mode": billing,
                    }
                )
                wf_inputs: list[CapacityWorkflowInput] = []
                for idx in range(len(current.workflows)):
                    path_val = form.get(f"wf_path_{idx}")
                    if path_val is None:
                        continue
                    refresh_val = int(
                        str(
                            form.get(
                                f"wf_refresh_{idx}",
                                current.workflows[idx].refresh_interval_minutes,
                            )
                        )
                    )
                    rows_val = int(
                        str(
                            form.get(
                                f"wf_rows_{idx}",
                                current.workflows[idx].source_rows_per_run,
                            )
                        )
                    )
                    vcores_raw = form.get(f"wf_vcores_{idx}")
                    vcores_val = (
                        int(str(vcores_raw))
                        if vcores_raw is not None and str(vcores_raw).strip()
                        else current.workflows[idx].spark_vcores
                    )
                    rt_raw = form.get(f"wf_runtime_{idx}")
                    rt_val = (
                        int(str(rt_raw).strip())
                        if rt_raw is not None and str(rt_raw).strip()
                        else None
                    )
                    wf_inputs.append(
                        CapacityWorkflowInput(
                            workflow_path=str(path_val),
                            refresh_interval_minutes=refresh_val,
                            source_rows_per_run=rows_val,
                            spark_vcores=vcores_val,
                            notebook_runtime_seconds=rt_val,
                            confirmed=True,
                        )
                    )
                estimate = service.update_capacity(
                    run.id,
                    CapacityUpdate(inputs=wf_inputs, settings=updated_settings),
                    business_domain,
                )
                saved_notice = (
                    f"Saved and recalculated capacity across {len(wf_inputs)} workflow(s)."
                    if wf_inputs
                    else "Updated portfolio capacity settings."
                )
            except (KeyError, ValueError) as exc:
                error = str(exc)
                estimate = _safe_capacity(service, run, business_domain)
        return templates.TemplateResponse(
            request,
            "partials/capacity.html",
            {
                "run": run,
                "estimate": estimate,
                "source_estimates": source_estimates,
                "projected_sku": _projected_sku(estimate),
                "error": error,
                "saved_notice": saved_notice,
                "business_domain": business_domain,
            },
        )

    @router.get("/ui/deployment", response_class=HTMLResponse)
    def ui_deployment(
        request: Request,
        run_id: str | None = None,
        workflow: str = "",
    ) -> HTMLResponse:
        _require_ui_feature("fabric_deployment")
        service = get_run_service()
        run = _resolve_active_run(service, run_id)
        generation_supported = (
            service.supports_generation(run.id)
            if run and run.status == "completed"
            else False
        )
        if (
            generation_supported
            and run
            and run.status == "completed"
            and run.routing_basis != "compiler_confirmed"
        ):
            try:
                service.ensure_fabric_fit(run.id)
                refreshed = service.get_run(run.id)
                if refreshed is not None:
                    run = refreshed
            except (KeyError, OSError, ValueError):
                pass
        targets = get_target_registry().list_providers()
        assessments = run.result.assessments if (run and run.result) else []
        selected_wf = next((wf for wf in assessments if wf.path == workflow), None)
        dep_counts = _deployment_counts(assessments)
        settings = Settings.from_environment()
        return templates.TemplateResponse(
            request,
            "partials/deployment.html",
            {
                "run": run,
                "targets": targets,
                "selected_workflow": workflow,
                "selected_wf": selected_wf,
                "dep_counts": dep_counts,
                "generation_supported": generation_supported,
                "allow_local_filesystem": settings.allow_local_filesystem,
                "artifact_dir": str(service.artifact_root),
                "feature_flags": service.feature_flags(),
            },
        )

    @router.post("/ui/deployment/preview", response_class=HTMLResponse)
    def ui_deployment_preview(
        request: Request,
        run_id: Annotated[str, Form()],
        target: Annotated[str, Form()] = "recommended",
        workflow: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        _require_ui_feature("fabric_deployment")
        service = get_run_service()
        settings = Settings.from_environment()
        error: str | None = None
        candidates: list[Candidate] = []
        saved_root: str | None = None
        chosen = target if target in (*_FABRIC_TARGETS, "recommended", "all") else "recommended"
        try:
            run = service.get_run(run_id)
            assessments = run.result.assessments if (run and run.result) else []
            scoped = [wf for wf in assessments if not workflow or wf.path == workflow]
            targets_by_workflow: dict[str, list[Target]] = {}
            for wf in scoped:
                if chosen == "recommended":
                    targets_by_workflow[wf.path] = list(_recommended_targets_for(wf))
                elif chosen == "all":
                    targets_by_workflow[wf.path] = list(_FABRIC_TARGETS)
                else:
                    targets_by_workflow[wf.path] = [cast(Target, chosen)]

            if settings.allow_local_filesystem:
                persisted = service.write_selected_artifacts(
                    run_id,
                    targets_by_workflow,
                    write_plan=chosen in {"recommended", "all"},
                    clean_unselected_targets=chosen == "recommended",
                )
                candidates = persisted.candidates
                saved_root = str(persisted.root)
            else:
                needed_targets = list(
                    dict.fromkeys(
                        t for selected in targets_by_workflow.values() for t in selected
                    )
                )
                by_target = {t: service.preview_candidates(run_id, t) for t in needed_targets}
                for wf_path, selected in targets_by_workflow.items():
                    for t in selected:
                        candidates.extend(
                            c for c in by_target.get(t, []) if c.workflow == wf_path
                        )
        except (KeyError, OSError, ValueError) as exc:
            error = str(exc)
        return templates.TemplateResponse(
            request,
            "partials/deployment_preview.html",
            {
                "candidates": candidates,
                "target": chosen,
                "saved_root": saved_root,
                "artifact_dir": str(service.artifact_root),
                "error": error,
            },
        )

    @router.post("/ui/deployment/dry-run", response_class=HTMLResponse)
    def ui_deployment_dry_run(
        request: Request,
        run_id: Annotated[str, Form()],
        workspace_id: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        _require_ui_feature("fabric_deployment")
        service = get_run_service()
        try:
            if not service.supports_generation(run_id):
                raise ValueError(
                    "This source plugin does not support Fabric code generation"
                )
            candidates = [
                c
                for t in _FABRIC_TARGETS
                for c in service.preview_candidates(run_id, t)
            ]
            result = dry_run(
                candidates,
                approved_workspace=os.getenv("ACCELERATOR_DEV_WORKSPACE"),
                requested_workspace=workspace_id.strip() or "dev",
            )
            return templates.TemplateResponse(
                request,
                "partials/deployment_result.html",
                {
                    "error": None,
                    "title": "Dry-Run Validation Result",
                    "status": "allowed" if result.allowed else "blocked",
                    "ok": result.allowed,
                    "message": (
                        f"Planned mutations: {len(result.planned_mutations)} · "
                        f"Blockers: {len(result.blockers)}"
                    ),
                    "details": json.dumps(result.model_dump(mode="json"), indent=2),
                },
            )
        except (KeyError, OSError, ValueError) as exc:
            return templates.TemplateResponse(
                request,
                "partials/deployment_result.html",
                {"error": str(exc)},
            )

    @router.post("/ui/deployment/dispatch", response_class=HTMLResponse)
    def ui_deployment_dispatch(
        request: Request,
        run_id: Annotated[str, Form()],
        provider: Annotated[Literal["github", "gitlab"], Form()],
        repository: Annotated[str, Form()],
        source_workflow: Annotated[str, Form()],
        target: Annotated[
            Literal["recommended", "notebook", "dataflow", "pipeline", "bundle"], Form()
        ] = "recommended",
        ref: Annotated[str, Form()] = "main",
    ) -> HTMLResponse:
        _require_ui_feature("fabric_deployment")
        try:
            service = get_run_service()
            if not service.supports_generation(run_id):
                raise ValueError(
                    "This source plugin does not support Fabric code generation"
                )
            resolved_target: DeploymentTarget
            if target == "recommended":
                run = service.get_run(run_id)
                assessments = run.result.assessments if (run and run.result) else []
                matched = next(
                    (wf for wf in assessments if wf.path == source_workflow.strip()), None
                )
                resolved_target = (
                    _recommended_deployment_target(matched) if matched is not None else "notebook"
                )
            else:
                resolved_target = target
            if provider == "github":
                gh_res = dispatch_github(
                    run_id,
                    GitHubDeploymentSelection(
                        repository_url=repository.strip(),
                        source_workflow=source_workflow.strip(),
                        target=resolved_target,
                        ref=ref.strip() or None,
                    ),
                )
                payload = gh_res.model_dump(mode="json")
                title = "GitHub Actions Dispatch"
            else:
                gl_res = dispatch_gitlab(
                    run_id,
                    GitLabDeploymentSelection(
                        project_url=repository.strip(),
                        source_workflow=source_workflow.strip(),
                        target=resolved_target,
                        ref=ref.strip() or None,
                    ),
                )
                payload = gl_res.model_dump(mode="json")
                title = "GitLab CI Dispatch"
            return templates.TemplateResponse(
                request,
                "partials/deployment_result.html",
                {
                    "error": None,
                    "title": title,
                    "status": "dispatched",
                    "ok": True,
                    "message": "Workflow dispatch accepted.",
                    "details": json.dumps(payload, indent=2),
                },
            )
        except (HTTPException, KeyError, OSError, ValueError) as exc:
            detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
            return templates.TemplateResponse(
                request,
                "partials/deployment_result.html",
                {"error": detail},
            )

    return router
