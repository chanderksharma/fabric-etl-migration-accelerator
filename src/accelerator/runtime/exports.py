"""Spreadsheet exports of assessment results."""

from __future__ import annotations

import csv
import io

from accelerator.runtime.models import Run
from etl_migration_core.sources.alteryx.graph import redact


def spreadsheet_safe_csv(value: str) -> str:
    """Prevent spreadsheet applications from interpreting exported text as formulas."""
    if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(
        ("=", "+", "-", "@")
    ):
        return "'" + value
    return value


def assessment_csv(run: Run, *, include_effort: bool) -> str:
    """Export one row per assessed workflow; effort only when the feature is enabled."""
    if run.result is None:
        raise ValueError("Run has no assessment results")
    output = io.StringIO()
    writer = csv.writer(output)
    columns = [
        "Workflow",
        "Business Domain",
        "Business Owner",
        "Tools",
        "Complexity",
        "Target",
    ]
    if include_effort:
        columns.append("Remaining effort days")
    writer.writerow(columns)
    for item in run.result.assessments:
        row: list[str | int | float] = [
            spreadsheet_safe_csv(redact(item.path)),
            spreadsheet_safe_csv(item.business_domain),
            spreadsheet_safe_csv(item.business_owner),
            item.tool_count,
            item.complexity_score,
            spreadsheet_safe_csv(item.recommended_target),
        ]
        if include_effort:
            row.append(item.estimated_effort_days)
        writer.writerow(row)
    return output.getvalue()
