"""Persistent feature controls for optional accelerator capabilities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict

FeatureKey = Literal[
    "capacity_planning",
    "fabric_deployment",
    "technical_details",
    "offline_dashboard",
    "migration_plan",
    "sharepoint_folder_intake",
    "estimated_person_days",
    "org_pricing_discounts",
    "feature_administration_link",
]


class FeatureFlags(BaseModel):
    """Global feature states. New capabilities default to enabled."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    capacity_planning: bool = True
    fabric_deployment: bool = True
    technical_details: bool = True
    offline_dashboard: bool = True
    migration_plan: bool = True
    sharepoint_folder_intake: bool = False
    estimated_person_days: bool = False
    org_pricing_discounts: bool = True
    feature_administration_link: bool = False

    def is_enabled(self, key: FeatureKey) -> bool:
        """Return whether one known feature is enabled."""
        return bool(getattr(self, key))


@dataclass(frozen=True, slots=True)
class FeatureDefinition:
    """Display metadata for one administrable feature."""

    key: FeatureKey
    name: str
    description: str
    impact: str


FEATURE_DEFINITIONS: tuple[FeatureDefinition, ...] = (
    FeatureDefinition(
        key="capacity_planning",
        name="Fabric Capacity Planning",
        description="Capacity sizing, demand inputs, pricing scenarios, and capacity exports.",
        impact="Hides Capacity Sizing and blocks capacity UI and API routes.",
    ),
    FeatureDefinition(
        key="fabric_deployment",
        name="Fabric Deployment",
        description="Compiler confirmation, generated artifacts, dry-runs, and CI dispatch.",
        impact="Hides Fabric Deployment and blocks generation and deployment operations.",
    ),
    FeatureDefinition(
        key="technical_details",
        name="Technical Details",
        description="Parsed tool, expression, connection, finding, and source graph evidence.",
        impact="Hides Technical Details and blocks evidence inspection routes.",
    ),
    FeatureDefinition(
        key="offline_dashboard",
        name="Offline Dashboard",
        description="Self-contained downloadable portfolio dashboard ZIP packages.",
        impact="Removes the download action and blocks offline dashboard generation.",
    ),
    FeatureDefinition(
        key="migration_plan",
        name="Migration Plan",
        description="Wave sequencing, effort planning, and migration-plan workflow views.",
        impact="Hides Migration Plan and blocks its UI route.",
    ),
    FeatureDefinition(
        key="sharepoint_folder_intake",
        name="SharePoint Folder Intake",
        description="Direct folder ingestion through SharePoint REST and interactive sign-in.",
        impact="Removes the SharePoint intake option and blocks SharePoint folder imports.",
    ),
    FeatureDefinition(
        key="estimated_person_days",
        name="Estimated Person Days",
        description="Deterministic remaining-effort estimates and delivery sensitivity views.",
        impact="Hides person-day estimates from UI, offline dashboards, and CSV exports.",
    ),
    FeatureDefinition(
        key="org_pricing_discounts",
        name="Organization Pricing Discounts",
        description=(
            "Apply customizable organization commercial discounts (from an installed "
            "pricing plugin or saved admin overrides) over built-in Azure Retail list pricing."
        ),
        impact=(
            "When disabled, capacity cost estimates use built-in public Azure Retail "
            "list pricing (0% org discount)."
        ),
    ),
    FeatureDefinition(
        key="feature_administration_link",
        name="Feature Administration Button",
        description="Workbench footer entry point to the standalone administration page.",
        impact="Hides the button only; the direct administration URL remains available.",
    ),
)


def feature_name(key: FeatureKey) -> str:
    """Return the administrator-facing name for one feature."""
    return next(feature.name for feature in FEATURE_DEFINITIONS if feature.key == key)


__all__ = [
    "FEATURE_DEFINITIONS",
    "FeatureDefinition",
    "FeatureFlags",
    "FeatureKey",
    "feature_name",
]
