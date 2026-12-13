"""Capacity estimation persistence and computation for completed runs."""

from __future__ import annotations

import csv
import io
from collections.abc import Callable, Sequence

from accelerator.runtime.models import Run
from accelerator.runtime.pricing_config import PricingConfigService
from accelerator.runtime.run_context import RunContext
from accelerator.runtime.run_reader import RunReader
from etl_migration_core.contracts.ir import EtlPackage
from etl_migration_core.contracts.spi import PricingDiscountProfile, TargetCapacityResult
from etl_migration_core.intake.domains import resolve_business_domain
from etl_migration_core.intake.schemas import WorkflowCandidateResponse
from etl_migration_core.sources.base import SourceCapacityAdapter, SourceDomainCapacityAdapter
from etl_target_fabric.capacity.model import (
    CAPACITY_MODEL_VERSION,
    CapacityPortfolioEstimate,
    CapacitySettings,
    CapacityUpdate,
    CapacityWorkflowInput,
    capacity_csv,
    estimate_capacity,
)

_INVALID_ROWS_CSV_HEADER = (
    "source_row",
    "job_name",
    "status",
    "reason",
    "start_time",
    "end_time",
    "driver_node_type",
    "max_workers",
    "avg_workers",
    "dbus",
    "cost_usd",
)


def _csv_cell(value: object) -> str:
    if value is None:
        return ""
    text = str(value)
    if text.startswith(("\t", "\r", "\n")) or text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def source_capacity_invalid_rows_csv(estimates: Sequence[TargetCapacityResult]) -> str:
    """Format auto-excluded invalid source capacity rows as a formula-safe UTF-8 CSV."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(_INVALID_ROWS_CSV_HEADER)
    for estimate in estimates:
        for row in estimate.excluded_rows:
            writer.writerow(
                [
                    _csv_cell(row.source_row),
                    _csv_cell(row.asset_name),
                    _csv_cell(row.status),
                    _csv_cell(row.reason),
                    _csv_cell(row.details.get("start_time")),
                    _csv_cell(row.details.get("end_time")),
                    _csv_cell(row.details.get("driver_node_type")),
                    _csv_cell(row.details.get("max_workers")),
                    _csv_cell(row.details.get("avg_workers")),
                    _csv_cell(row.details.get("dbus")),
                    _csv_cell(row.details.get("cost_usd")),
                ]
            )
    return "\ufeff" + buffer.getvalue()


def source_capacity_pricing_stale(
    item: TargetCapacityResult,
    profile: PricingDiscountProfile,
) -> bool:
    """Whether a stored source estimate was priced with a different profile than ``profile``."""
    metrics = item.summary_metrics
    if str(metrics.get("pricing_basis") or "").casefold() != profile.pricing_basis.casefold():
        return True
    if str(metrics.get("pricing_source") or "") != profile.display_name:
        return True
    for metric_key, expected in (
        ("dbu_discount", profile.dbu_discount),
        ("vm_payg_discount", profile.vm_payg_discount),
        ("vm_ri_discount", profile.vm_ri_discount),
    ):
        raw = metrics.get(metric_key)
        if isinstance(raw, int | float) and abs(float(raw) - expected) > 1e-6:
            return True
    return False


def estimate_source_capacity(
    adapter: SourceCapacityAdapter,
    package: EtlPackage,
    pricing_profile: PricingDiscountProfile,
) -> TargetCapacityResult:
    """Ask a source plugin for its estimate; plugins predating pricing profiles still work."""
    try:
        return adapter.estimate_source_capacity(
            package,
            pricing_profile=pricing_profile,  # type: ignore[call-arg]
        )
    except TypeError:
        return adapter.estimate_source_capacity(package)


def estimate_source_domain_capacity(
    adapter: SourceDomainCapacityAdapter,
    package: EtlPackage,
    business_domain: str,
    mappings: dict[str, str],
    pricing_profile: PricingDiscountProfile,
) -> TargetCapacityResult:
    try:
        return adapter.estimate_source_capacity_for_domain(
            package,
            business_domain,
            mappings,
            pricing_profile=pricing_profile,  # type: ignore[call-arg]
        )
    except TypeError:
        return adapter.estimate_source_capacity_for_domain(package, business_domain, mappings)


class CapacityService:
    """Persist mutable capacity inputs and compute deterministic Fabric capacity estimates."""

    def __init__(
        self,
        context: RunContext,
        reader: RunReader,
        parse_item: Callable[[WorkflowCandidateResponse], EtlPackage],
        pricing: PricingConfigService,
    ) -> None:
        self._context = context
        self._store = context.store
        self._reader = reader
        self._parse_item = parse_item
        self._pricing = pricing

    def get_capacity(self, identity: str, business_domain: str = "") -> CapacityPortfolioEstimate:
        """Return the deterministic capacity estimate for a completed run."""
        return self.estimate_for_run(
            identity,
            self._reader.get_run(identity),
            business_domain,
            pricing_profile=self._pricing.active_pricing_profile(),
        )

    def update_capacity(
        self,
        identity: str,
        update: CapacityUpdate,
        business_domain: str = "",
    ) -> CapacityPortfolioEstimate:
        """Persist mutable capacity inputs and return the recomputed estimate."""
        return self.update(
            identity,
            self._reader.get_run(identity),
            update,
            business_domain,
            pricing_profile=self._pricing.active_pricing_profile(),
        )

    def export_capacity_csv(self, identity: str) -> str:
        """Export the current capacity estimate as CSV."""
        return self.to_csv(self.get_capacity(identity))

    def get_source_capacity(
        self,
        identity: str,
        business_domain: str = "",
    ) -> list[TargetCapacityResult]:
        """Return capacity estimates contributed by installed source plugins."""
        run = self._reader.get_run(identity, include_result=False)
        pricing_profile = self._pricing.active_pricing_profile()
        registry = self._context.source_registry
        if business_domain:
            snapshot = self._reader.snapshot(run.snapshot_id)
            run_mappings = {
                **snapshot.business_domains,
                **run.business_domains,
            }
            estimates: list[TargetCapacityResult] = []
            for item in snapshot.workflows:
                adapter = registry.get(item.adapter_id)
                if not isinstance(adapter, SourceDomainCapacityAdapter):
                    continue
                package = self._parse_item(item)
                effective_mappings = dict(run_mappings)
                for asset in package.assets:
                    asset_path = "/".join(part for part in (asset.folder, asset.name) if part)
                    assessment_path = (
                        f"{item.display_path}!{asset_path}" if asset_path else item.display_path
                    )
                    current_domain = str(asset.metadata.get("business_domain") or "Unassigned")
                    effective_mappings[asset.native_id] = resolve_business_domain(
                        assessment_path,
                        asset.native_id,
                        current_domain,
                        run_mappings,
                    )
                estimates.append(
                    estimate_source_domain_capacity(
                        adapter,
                        package,
                        business_domain,
                        effective_mappings,
                        pricing_profile,
                    )
                )
            return estimates
        stored = self._context.repository.source_capacity_results(identity)
        # Recompute live when toggling or editing org pricing so built-in catalogs reflect
        # the current Azure Retail vs. org discount configuration immediately.
        if stored and any(
            source_capacity_pricing_stale(item, pricing_profile) for item in stored
        ):
            try:
                snapshot = self._reader.snapshot(run.snapshot_id, verify_files=False)
                recomputed: list[TargetCapacityResult] = []
                for item in snapshot.workflows:
                    adapter = registry.get(item.adapter_id)
                    if not isinstance(adapter, SourceCapacityAdapter):
                        continue
                    recomputed.append(
                        estimate_source_capacity(
                            adapter,
                            self._parse_item(item),
                            pricing_profile,
                        )
                    )
                if recomputed:
                    return recomputed
            except (KeyError, OSError, ValueError):
                pass
        return stored

    def estimate_for_run(
        self,
        identity: str,
        run: Run,
        business_domain: str = "",
        *,
        pricing_profile: PricingDiscountProfile | None = None,
    ) -> CapacityPortfolioEstimate:
        """Compute the portfolio capacity estimate for a completed run."""
        if run.status != "completed" or run.result is None:
            raise ValueError("Complete an assessment before estimating capacity")
        assessments = [
            assessment
            for assessment in run.result.assessments
            if not business_domain or assessment.business_domain == business_domain
        ]
        defaults = {
            assessment.path: CapacityWorkflowInput(workflow_path=assessment.path)
            for assessment in assessments
            if assessment.capacity_profile is not None
        }
        with self._store.connection() as connection:
            settings_row = connection.execute(
                "SELECT settings_json FROM capacity_settings WHERE run_id=?",
                (identity,),
            ).fetchone()
            input_rows = connection.execute(
                "SELECT workflow_path,input_json FROM capacity_inputs WHERE run_id=?",
                (identity,),
            ).fetchall()
            if settings_row is None:
                settings = CapacitySettings()
                connection.execute(
                    "INSERT INTO capacity_settings VALUES (?,?) ON CONFLICT(run_id) DO NOTHING",
                    (identity, settings.model_dump_json()),
                )
            else:
                settings = CapacitySettings.model_validate_json(
                    settings_row["settings_json"]
                ).model_copy(update={"model_version": CAPACITY_MODEL_VERSION})
            persisted = {
                row["workflow_path"]: CapacityWorkflowInput.model_validate_json(row["input_json"])
                for row in input_rows
            }
            missing_rows = [
                (identity, workflow_path, workflow_input.model_dump_json())
                for workflow_path, workflow_input in defaults.items()
                if workflow_path not in persisted
            ]
            if missing_rows:
                connection.executemany(
                    """INSERT INTO capacity_inputs VALUES (?,?,?)
                    ON CONFLICT(run_id,workflow_path) DO NOTHING""",
                    missing_rows,
                )
        return estimate_capacity(
            assessments,
            {
                path: persisted.get(path, workflow_input)
                for path, workflow_input in defaults.items()
            },
            settings,
            pricing_profile=pricing_profile,
        )

    def update(
        self,
        identity: str,
        run: Run,
        update: CapacityUpdate,
        business_domain: str = "",
        *,
        pricing_profile: PricingDiscountProfile | None = None,
    ) -> CapacityPortfolioEstimate:
        """Persist updated operational inputs/settings and recompute the estimate."""
        if run.status != "completed" or run.result is None:
            raise ValueError("Complete an assessment before estimating capacity")
        known_paths = {
            assessment.path
            for assessment in run.result.assessments
            if not business_domain or assessment.business_domain == business_domain
            if assessment.capacity_profile is not None
        }
        unknown = sorted(
            workflow.workflow_path
            for workflow in update.inputs
            if workflow.workflow_path not in known_paths
        )
        if unknown:
            raise KeyError(f"Unknown capacity workflow: {unknown[0]}")
        with self._store.connection() as connection:
            if update.settings is not None:
                connection.execute(
                    """INSERT INTO capacity_settings VALUES (?,?)
                    ON CONFLICT(run_id) DO UPDATE SET settings_json=excluded.settings_json""",
                    (identity, update.settings.model_dump_json()),
                )
            if update.inputs:
                connection.executemany(
                    """INSERT INTO capacity_inputs VALUES (?,?,?)
                    ON CONFLICT(run_id,workflow_path)
                    DO UPDATE SET input_json=excluded.input_json""",
                    [
                        (identity, workflow.workflow_path, workflow.model_dump_json())
                        for workflow in update.inputs
                    ],
                )
        return self.estimate_for_run(
            identity,
            run,
            business_domain,
            pricing_profile=pricing_profile,
        )

    @staticmethod
    def to_csv(estimate: CapacityPortfolioEstimate) -> str:
        """Export one capacity estimate as CSV."""
        return capacity_csv(estimate)
