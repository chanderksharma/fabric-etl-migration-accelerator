"""Optional workflow-to-business-domain mapping support."""

from __future__ import annotations

import csv
from pathlib import Path

DOMAIN_MAPPING_FILENAME = "business-domain-map.csv"


def load_business_domain_mapping(source: Path) -> dict[str, str]:
    """Load an adjacent mapping file keyed by workflow path, native ID, or job name."""
    mapping_path = (
        source / DOMAIN_MAPPING_FILENAME
        if source.is_dir()
        else source.parent / DOMAIN_MAPPING_FILENAME
    )
    if not mapping_path.is_file():
        return {}
    with mapping_path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != ["workflow_path", "business_domain"]:
            raise ValueError(
                f"{DOMAIN_MAPPING_FILENAME} must contain workflow_path,business_domain"
            )
        mapping: dict[str, str] = {}
        for row_number, row in enumerate(reader, start=2):
            workflow = (row.get("workflow_path") or "").strip()
            domain = (row.get("business_domain") or "").strip()
            if not workflow or not domain:
                raise ValueError(
                    f"{DOMAIN_MAPPING_FILENAME} row {row_number} has an empty value"
                )
            existing = mapping.get(workflow)
            if existing is not None and existing != domain:
                raise ValueError(
                    f"{DOMAIN_MAPPING_FILENAME} has conflicting mappings for {workflow}"
                )
            mapping[workflow] = domain
    return mapping


def resolve_business_domain(
    path: str,
    native_id: str | None,
    current: str,
    mappings: dict[str, str],
) -> str:
    """Apply an explicit mapping before falling back to source metadata."""
    return resolve_workflow_value(path, native_id, current, mappings)


def resolve_workflow_value(
    path: str,
    native_id: str | None,
    current: str,
    mappings: dict[str, str],
) -> str:
    """Resolve a workflow override using stable path and native-ID candidates."""
    candidates = (
        path,
        native_id or "",
        path.rsplit("/", 1)[-1],
        path.rsplit("!", 1)[-1],
    )
    return next(
        (mappings[key] for key in candidates if key and key in mappings),
        current or "Unassigned",
    )
