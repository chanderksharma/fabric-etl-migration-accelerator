"""Presentation models and pure view-model builders for the analyst workbench pages."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from accelerator.delivery.base import DeploymentTarget
from accelerator.runtime.features import FeatureFlags
from accelerator.runtime.models import Run, RunStatus, SnapshotPreview
from accelerator.runtime.runs import RunService
from accelerator.ui.readiness import build_leadership_governance, summarize_connector_readiness
from etl_migration_core.contracts.spi import TargetCapacityResult
from etl_migration_core.sources.base import SourceFileDiscoveryAdapter
from etl_target_fabric.assessment.schemas import WorkflowAssessmentResponse
from etl_target_fabric.capacity.model import CapacityPortfolioEstimate
from etl_target_fabric.compilers.alteryx import Target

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


def safe_capacity(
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


def safe_source_capacity(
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


def source_family_options(service: RunService) -> tuple[SourceFamilyOption, ...]:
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


def intake_source_context(
    service: RunService,
    source_family: str,
) -> dict[str, object]:
    options = source_family_options(service)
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


def validate_source_family(
    snapshot: SnapshotPreview,
    source_family: str,
    service: RunService,
) -> None:
    option = next(
        (
            candidate
            for candidate in source_family_options(service)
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


def recommended_targets_for(wf: WorkflowAssessmentResponse) -> tuple[Target, ...]:
    """Return the compiler target kind(s) matching a workflow's confirmed Fabric recommendation."""
    found: list[Target] = []
    for comp in wf.target_components:
        mapped = _COMPONENT_TO_TARGET.get(comp)
        if mapped and mapped not in found:
            found.append(mapped)
    if not found and wf.recommended_target in _COMPONENT_TO_TARGET:
        found.append(_COMPONENT_TO_TARGET[wf.recommended_target])
    return tuple(found) if found else ("notebook",)


def recommended_deployment_target(wf: WorkflowAssessmentResponse) -> DeploymentTarget:
    """Resolve the single CI/CD DeploymentTarget matching a workflow's confirmed Fabric route."""
    rec = recommended_targets_for(wf)
    if len(rec) > 1:
        return "bundle"
    return rec[0]


def deployment_counts(assessments: list[WorkflowAssessmentResponse]) -> dict[str, int]:
    counts = {"dataflow": 0, "notebook": 0, "pipeline": 0, "manual": 0}
    for wf in assessments:
        if wf.recommended_target == "Manual rework":
            counts["manual"] += 1
            continue
        for t in recommended_targets_for(wf):
            counts[t] += 1
    return counts


def projected_sku_label(estimate: CapacityPortfolioEstimate | None) -> str:
    if estimate is None or estimate.status == "not_available":
        return "Not available"
    for sc in estimate.scenarios:
        if sc.name == "Balance":
            return sc.recommended_sku
    return estimate.scenarios[0].recommended_sku if estimate.scenarios else "Not available"


def review_priority(value: int, medium: int, high: int) -> str:
    if value >= high:
        return "High"
    if value >= medium:
        return "Medium"
    return "Low"


def tool_mapping_bars(assessments: list[WorkflowAssessmentResponse]) -> list[tuple[str, int, str]]:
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


def summarize_waves(assessments: list[WorkflowAssessmentResponse]) -> list[WaveSummary]:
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


def summarize_portfolio(
    run: Run,
    capacity: CapacityPortfolioEstimate | None = None,
    source_capacity: list[TargetCapacityResult] | None = None,
    business_domain: str = "",
) -> PortfolioSummary:
    filtered_assessments = domain_assessments(run, business_domain)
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
        else projected_sku_label(capacity)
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


def resolve_active_run(service: RunService, run_id: str | None) -> Run | None:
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


def recent_runs(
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


def business_domain_options(run: Run | None) -> list[str]:
    if run is None or run.result is None:
        return []
    return sorted(
        {item.business_domain or "Unassigned" for item in run.result.assessments},
        key=str.casefold,
    )


def normalize_business_domain(run: Run | None, business_domain: str) -> str:
    if not business_domain:
        return ""
    return business_domain if business_domain in business_domain_options(run) else ""


def domain_assessments(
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


def portfolio_context(
    service: RunService,
    feature_flags: FeatureFlags,
    run: Run | None,
    business_domain: str = "",
) -> dict[str, object]:
    completed = run is not None and run.status == "completed"
    cap = (
        safe_capacity(service, run, business_domain)
        if feature_flags.capacity_planning
        else None
    )
    source_capacity = (
        safe_source_capacity(service, run, business_domain)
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
        summarize_portfolio(run, cap, source_capacity, business_domain)
        if run
        else None
    )
    assessments = domain_assessments(run, business_domain) if run else []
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
