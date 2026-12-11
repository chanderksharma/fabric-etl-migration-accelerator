"""Executive readiness, connector classification, and cross-wave coupling summaries."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from etl_target_fabric.assessment.schemas import WorkflowAssessmentResponse

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_FILE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".avro",
        ".csv",
        ".dat",
        ".json",
        ".orc",
        ".parquet",
        ".qvd",
        ".tsv",
        ".txt",
        ".xls",
        ".xlsb",
        ".xlsm",
        ".xlsx",
        ".xml",
        ".yxdb",
    }
)
_CLOUD_STORAGE_TOKENS: tuple[str, ...] = (
    "abfss://",
    "abfs://",
    "s3://",
    "gs://",
    "onelake://",
    ".blob.core.windows.net",
    ".dfs.core.windows.net",
    "onelake.dfs.fabric.microsoft.com",
)
_RELATIONAL_DB_TOKENS: tuple[str, ...] = (
    "odbc:",
    "aka:",
    "jdbc:",
    "oci:",
    "oledb:",
    "server=",
    "dsn=",
    "driver=",
    "sqlserver",
    "sql server",
    "oracle",
    "postgres",
    "mysql",
    "mariadb",
    "snowflake",
    "teradata",
    "redshift",
    "bigquery",
    "synapse",
    "db2",
    "sap",
    "hana",
)

_CATEGORY_ORDER: tuple[tuple[str, str, str], ...] = (
    (
        "Local / File Share",
        "Stage files in OneLake / ADLS or configure File Gateway",
        "warn",
    ),
    (
        "Relational / Enterprise DB",
        "Plan On-Premises / VNet Data Gateway & credential bindings",
        "warn",
    ),
    (
        "SharePoint / Web / API",
        "Configure SharePoint / Web connector & Entra authentication",
        "info",
    ),
    (
        "Cloud Storage / OneLake",
        "Bind via OneLake Shortcut or native cloud connection",
        "ok",
    ),
    (
        "Named Dataset / Table",
        "Confirm physical source connector, schema, and gateway binding",
        "info",
    ),
)


@dataclass(frozen=True)
class ConnectorCategorySummary:
    category: str
    count: int
    action: str
    tone: str


@dataclass(frozen=True)
class SharedCouplingItem:
    name: str
    kind: str
    workflow_count: int
    waves: tuple[str, ...]
    cross_wave: bool


@dataclass(frozen=True)
class ConnectorReadinessSummary:
    total_unique_endpoints: int
    gateway_or_file_redesign_count: int
    shared_count: int
    cross_wave_count: int
    by_category: tuple[ConnectorCategorySummary, ...]
    shared_items: tuple[SharedCouplingItem, ...]


@dataclass(frozen=True)
class ScorecardItem:
    label: str
    detail: str
    status: str
    tone: str


@dataclass(frozen=True)
class DecisionBrief:
    decision_requested: str
    funding_boundary: str
    conditions: str
    next_gate: str


def is_assigned_metadata(value: str | None) -> bool:
    """Return True when a business domain or owner is explicitly assigned."""
    cleaned = (value or "").strip().casefold()
    return bool(cleaned) and cleaned != "unassigned"


def normalize_endpoint(raw: str) -> str:
    """Strip Alteryx Excel sheet suffixes and whitespace for deduplication."""
    base = raw.split("|||", 1)[0].strip()
    return base or raw.strip()


def classify_endpoint(raw: str) -> str:
    """Classify one parsed source/target endpoint into an operational connector bucket."""
    normalized = normalize_endpoint(raw)
    lower = normalized.casefold()
    if any(token in lower for token in _CLOUD_STORAGE_TOKENS):
        return "Cloud Storage / OneLake"
    if (
        "sharepoint" in lower
        or lower.startswith(("http://", "https://"))
    ):
        return "SharePoint / Web / API"
    if any(token in lower for token in _RELATIONAL_DB_TOKENS):
        return "Relational / Enterprise DB"
    if (
        _WINDOWS_DRIVE_RE.match(normalized)
        or normalized.startswith(("\\\\", "//", "./", ".\\", "../", "..\\"))
        or Path(normalized.replace("\\", "/")).suffix.casefold() in _FILE_EXTENSIONS
    ):
        return "Local / File Share"
    return "Named Dataset / Table"


def summarize_connector_readiness(
    assessments: list[WorkflowAssessmentResponse],
    *,
    wave_label_fn: Callable[[str], str] | None = None,
) -> ConnectorReadinessSummary:
    """Summarize connector categories, shared endpoints/macros, and cross-wave coupling."""
    format_wave: Callable[[str], str] = (
        wave_label_fn if wave_label_fn is not None else (lambda w: w)
    )

    endpoint_display: dict[str, str] = {}
    endpoint_workflows: dict[str, set[str]] = defaultdict(set)
    endpoint_waves: dict[str, set[str]] = defaultdict(set)

    dep_display: dict[str, str] = {}
    dep_workflows: dict[str, set[str]] = defaultdict(set)
    dep_waves: dict[str, set[str]] = defaultdict(set)

    for item in assessments:
        wave = str(format_wave(item.migration_wave))
        for raw_ep in item.data_sources:
            clean = normalize_endpoint(raw_ep)
            if not clean:
                continue
            key = clean.casefold()
            endpoint_display.setdefault(key, clean)
            endpoint_workflows[key].add(item.path)
            endpoint_waves[key].add(wave)
        for raw_dep in item.dependencies:
            clean_dep = raw_dep.strip()
            if not clean_dep:
                continue
            key = clean_dep.casefold()
            dep_display.setdefault(key, clean_dep)
            dep_workflows[key].add(item.path)
            dep_waves[key].add(wave)

    category_counts: Counter[str] = Counter(
        classify_endpoint(display) for display in endpoint_display.values()
    )
    by_category = tuple(
        ConnectorCategorySummary(
            category=name,
            count=category_counts[name],
            action=action,
            tone=tone,
        )
        for name, action, tone in _CATEGORY_ORDER
        if category_counts[name] > 0
    )

    shared: list[SharedCouplingItem] = []
    for key, workflows in endpoint_workflows.items():
        if len(workflows) >= 2:
            waves = tuple(sorted(endpoint_waves[key]))
            shared.append(
                SharedCouplingItem(
                    name=endpoint_display[key],
                    kind="Endpoint",
                    workflow_count=len(workflows),
                    waves=waves,
                    cross_wave=len(waves) >= 2,
                )
            )
    for key, workflows in dep_workflows.items():
        if len(workflows) >= 2:
            waves = tuple(sorted(dep_waves[key]))
            dep_name = dep_display[key]
            kind = "Macro" if dep_name.casefold().endswith(".yxmc") else "Dependency"
            shared.append(
                SharedCouplingItem(
                    name=dep_name,
                    kind=kind,
                    workflow_count=len(workflows),
                    waves=waves,
                    cross_wave=len(waves) >= 2,
                )
            )

    shared.sort(key=lambda item: (not item.cross_wave, -item.workflow_count, item.name.casefold()))
    gateway_or_file = (
        category_counts["Local / File Share"] + category_counts["Relational / Enterprise DB"]
    )
    return ConnectorReadinessSummary(
        total_unique_endpoints=len(endpoint_display),
        gateway_or_file_redesign_count=gateway_or_file,
        shared_count=len(shared),
        cross_wave_count=sum(1 for item in shared if item.cross_wave),
        by_category=by_category,
        shared_items=tuple(shared[:12]),
    )


def build_leadership_governance(
    assessments: list[WorkflowAssessmentResponse],
    *,
    native_ready: int,
    native_with_findings: int,
    ready_pct: int,
    manual_rework: int,
    high_complexity: int,
    failed_count: int,
    projected_sku: str,
    has_capacity: bool,
    source_generation_supported: bool,
    connector_readiness: ConnectorReadinessSummary,
    capacity_enabled: bool,
    migration_plan_enabled: bool,
) -> tuple[DecisionBrief, tuple[ScorecardItem, ...], int, int]:
    """Build data-driven Decision Brief and Leadership Scorecard from assessed evidence."""
    total = len(assessments)
    assigned_owners = sum(1 for item in assessments if is_assigned_metadata(item.business_owner))
    owner_pct = round((assigned_owners / total) * 100) if total else 0

    # 1. Technology readiness
    if not source_generation_supported:
        tech_item = ScorecardItem(
            label="Technology readiness",
            detail=(
                f"{total} job(s) assessed from telemetry; validate notebook/library code "
                "before build estimation."
            ),
            status="Amber",
            tone="warn",
        )
    elif total > 0 and manual_rework == 0 and native_with_findings == 0:
        tech_item = ScorecardItem(
            label="Technology readiness",
            detail=f"All {total} workflow(s) are ready for Fabric code generation.",
            status="Green",
            tone="ok",
        )
    elif ready_pct >= 70:
        tech_item = ScorecardItem(
            label="Technology readiness",
            detail=(
                f"{native_ready} of {total} workflow(s) ({ready_pct}%) have automated "
                f"Fabric routes; {manual_rework} custom build."
            ),
            status="Amber",
            tone="warn",
        )
    else:
        tech_item = ScorecardItem(
            label="Technology readiness",
            detail=(
                f"{native_ready} of {total} workflow(s) ({ready_pct}%) have automated "
                f"Fabric routes; {manual_rework} require custom build."
            ),
            status="Red",
            tone="err",
        )

    # 2. Business ownership (dynamically reflects assigned owners!)
    if total > 0 and owner_pct == 100:
        owner_item = ScorecardItem(
            label="Business ownership",
            detail=(
                f"All {total} workflow(s) have an assigned business owner; "
                "confirm SLA & criticality tiers."
            ),
            status="Green",
            tone="ok",
        )
    elif assigned_owners > 0:
        owner_item = ScorecardItem(
            label="Business ownership",
            detail=(
                f"{assigned_owners} of {total} workflow(s) ({owner_pct}%) have an assigned "
                "business owner; assign remaining owners before cutover."
            ),
            status="Amber",
            tone="warn",
        )
    else:
        owner_item = ScorecardItem(
            label="Business ownership",
            detail=(
                f"0 of {total} workflow(s) have an assigned business owner; "
                "assign owners, criticality, and SLAs."
            ),
            status="Red",
            tone="err",
        )

    # 3. Connector & cutover readiness
    if connector_readiness.total_unique_endpoints == 0:
        connector_item = ScorecardItem(
            label="Connector & cutover readiness",
            detail=(
                "No source/target endpoints parsed (telemetry-only); "
                "inventory connections before pilot."
            ),
            status="Amber",
            tone="warn",
        )
    elif connector_readiness.cross_wave_count > 0:
        connector_item = ScorecardItem(
            label="Connector & cutover readiness",
            detail=(
                f"{connector_readiness.total_unique_endpoints} unique endpoint(s); "
                f"{connector_readiness.cross_wave_count} shared across multiple waves "
                "(plan staging/dual-run cutover)."
            ),
            status="Amber",
            tone="warn",
        )
    elif connector_readiness.gateway_or_file_redesign_count > 0:
        connector_item = ScorecardItem(
            label="Connector & cutover readiness",
            detail=(
                f"{connector_readiness.total_unique_endpoints} unique endpoint(s); "
                f"{connector_readiness.gateway_or_file_redesign_count} need OneLake file "
                "staging or Data Gateway setup."
            ),
            status="Amber",
            tone="warn",
        )
    else:
        connector_item = ScorecardItem(
            label="Connector & cutover readiness",
            detail=(
                f"{connector_readiness.total_unique_endpoints} unique endpoint(s) with "
                "no cross-wave coupling detected."
            ),
            status="Green",
            tone="ok",
        )

    scorecard: list[ScorecardItem] = [tech_item, owner_item, connector_item]

    # 4. Business case & capacity
    if capacity_enabled:
        if has_capacity:
            scorecard.append(
                ScorecardItem(
                    label="Business case & capacity",
                    detail=(
                        f"Preliminary capacity exists ({projected_sku}); "
                        "validate pilot CU consumption and TCO."
                    ),
                    status="Amber",
                    tone="warn",
                )
            )
        else:
            scorecard.append(
                ScorecardItem(
                    label="Business case & capacity",
                    detail="Cost, capacity, and benefit evidence are missing.",
                    status="Red",
                    tone="err",
                )
            )

    # 5. Delivery governance
    if migration_plan_enabled:
        if (
            total > 0
            and owner_pct == 100
            and connector_readiness.cross_wave_count == 0
            and manual_rework == 0
            and failed_count == 0
        ):
            scorecard.append(
                ScorecardItem(
                    label="Delivery governance",
                    detail="Wave exit gates, owners, and clean wave boundaries are in place.",
                    status="Green",
                    tone="ok",
                )
            )
        else:
            notes: list[str] = []
            if owner_pct < 100:
                notes.append(f"{assigned_owners}/{total} owners assigned")
            if connector_readiness.cross_wave_count:
                notes.append(
                    f"{connector_readiness.cross_wave_count} cross-wave shared dependency item(s)"
                )
            if high_complexity:
                notes.append(f"{high_complexity} high-complexity workflow(s)")
            detail_suffix = "; ".join(notes) if notes else "pilot exit validation pending"
            scorecard.append(
                ScorecardItem(
                    label="Delivery governance",
                    detail=f"Wave exit gates defined; {detail_suffix}.",
                    status="Amber",
                    tone="warn",
                )
            )

    # Dynamic Decision Brief
    ready_for_wave1 = (
        source_generation_supported
        and total > 0
        and manual_rework == 0
        and high_complexity == 0
        and failed_count == 0
        and owner_pct == 100
    )
    conditions: list[str] = []
    if owner_pct < 100:
        conditions.append("Owner assignment")
    if connector_readiness.gateway_or_file_redesign_count > 0:
        conditions.append("Gateway / OneLake staging")
    if connector_readiness.cross_wave_count > 0:
        conditions.append("Cross-wave cutover plan")
    conditions.append("Parity thresholds")
    if capacity_enabled:
        conditions.append("Capacity pilot")

    brief = DecisionBrief(
        decision_requested=(
            "Approve Wave 1 mobilization"
            if ready_for_wave1
            else "Approve controlled pilot mobilization"
        ),
        funding_boundary=(
            "Wave 1 prerequisites & controlled pilot"
            if migration_plan_enabled
            else "Controlled pilot prerequisites"
        ),
        conditions=", ".join(conditions),
        next_gate=(
            "Wave 1 production cutover sign-off"
            if ready_for_wave1
            else "Pilot exit review before scale-out"
        ),
    )
    return brief, tuple(scorecard), assigned_owners, owner_pct
