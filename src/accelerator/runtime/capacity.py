"""Capacity estimation persistence and computation for completed runs."""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence

from accelerator.runtime.models import Run
from accelerator.runtime.store import RunStore
from etl_migration_core.contracts.spi import PricingDiscountProfile, TargetCapacityResult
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


class CapacityService:
    """Persist mutable capacity inputs and compute deterministic Fabric capacity estimates."""

    def __init__(self, store: RunStore) -> None:
        self._store = store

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
                    "INSERT INTO capacity_settings VALUES (?,?)",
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
                    "INSERT INTO capacity_inputs VALUES (?,?,?)",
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
