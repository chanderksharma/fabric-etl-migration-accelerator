"""Pure dev deployment planning; no cloud client or network imports."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from etl_migration_core.contracts.spi import TargetArtifact, TargetDryRunResult
from etl_target_fabric.compilers.alteryx import Candidate
from etl_target_fabric.delivery.artifact_writer import (
    FABRIC_ITEM_TYPES,
    IdentityMode,
    fabric_item_identity,
)

FABRIC_PROVIDER_VERSION = "1.0.0"


class ExistingFabricItem(BaseModel):
    """An item already present in the target workspace, as reported by the caller."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    item_id: str = Field(min_length=1, max_length=256)
    item_type: str = Field(min_length=1, max_length=64)
    display_name: str | None = Field(default=None, max_length=256)
    logical_id: str | None = Field(default=None, max_length=64)


class DryRunResult(BaseModel):
    allowed: bool = False
    workspace: str
    blockers: list[str]
    warnings: list[str] = []
    planned_mutations: list[str] = []
    compensation: list[str] = []


_PlanItem = tuple[str, str, bool, bool, str | None]


def _match_existing(
    existing_items: Sequence[ExistingFabricItem],
    *,
    item_type: str,
    display_name: str,
    logical_id: str | None,
) -> str | None:
    """Return the existing item ID matched by logical ID, else by item type + display name."""
    if logical_id is not None:
        for item in existing_items:
            if item.logical_id == logical_id:
                return item.item_id
    for item in existing_items:
        if (
            item.display_name is not None
            and item.item_type.casefold() == item_type.casefold()
            and item.display_name.casefold() == display_name.casefold()
        ):
            return item.item_id
    return None


def _plan_items(
    items: Sequence[_PlanItem],
    *,
    approved_workspace: str | None,
    requested_workspace: str,
    item_noun: str,
) -> tuple[list[str], list[str], list[str], list[str]]:
    blockers: list[str] = []
    if not approved_workspace:
        blockers.append("An approved dev workspace identity has not been configured")
    elif requested_workspace != approved_workspace:
        blockers.append("Requested workspace is not the approved dev workspace")
    if not items:
        blockers.append(f"No generated {item_noun}s were supplied")
    if any(not deployable for _, _, deployable, _, _ in items):
        blockers.append(f"One or more {item_noun}s have no deployable Fabric definition")
    deployable_items = [item for item in items if item[2]]
    warnings = [
        "Generated definitions are unvalidated and require independent semantic parity",
        *(
            ["One or more items require runtime source bindings after deployment"]
            if any(not runtime_ready for _, _, _, runtime_ready, _ in items)
            else []
        ),
        *(
            [
                "One or more existing workspace items will be overwritten; export their "
                "current definitions before deployment"
            ]
            if any(existing is not None for *_, existing in deployable_items)
            else []
        ),
    ]
    mutations: list[str] = []
    compensation: list[str] = []
    for workflow, target_kind, _, _, existing in deployable_items:
        if existing is None:
            mutations.append(f"Create {target_kind} item for {workflow}")
            compensation.append(
                f"Delete the {target_kind} item created for {workflow} if a later step fails"
            )
        else:
            mutations.append(f"Update {target_kind} item {existing} for {workflow}")
            compensation.append(
                f"Restore the exported definition of {target_kind} item {existing} "
                f"for {workflow} if a later step fails"
            )
    return blockers, warnings, mutations, compensation


def dry_run(
    candidates: list[Candidate],
    *,
    approved_workspace: str | None,
    requested_workspace: str,
    existing_items: Sequence[ExistingFabricItem] = (),
    identity_mode: IdentityMode = "content",
) -> DryRunResult:
    """Plan a dev deployment; ``existing_items`` turns matching Creates into Updates."""
    items: list[_PlanItem] = []
    for c in candidates:
        existing: str | None = None
        if existing_items:
            identity = fabric_item_identity(c, identity_mode=identity_mode)
            existing = _match_existing(
                existing_items,
                item_type=identity.item_type,
                display_name=identity.display_name,
                logical_id=identity.logical_id,
            )
        items.append((c.workflow, c.target, c.deployable, c.runtime_ready, existing))
    blockers, warnings, mutations, compensation = _plan_items(
        items,
        approved_workspace=approved_workspace,
        requested_workspace=requested_workspace,
        item_noun="candidate",
    )
    return DryRunResult(
        allowed=not blockers,
        workspace=requested_workspace,
        blockers=blockers,
        warnings=warnings,
        planned_mutations=mutations,
        compensation=compensation,
    )


def plan_target_dry_run(
    artifacts: Sequence[TargetArtifact],
    *,
    approved_destination: str | None,
    requested_destination: str,
    provider_version: str = FABRIC_PROVIDER_VERSION,
    existing_items: Sequence[ExistingFabricItem] = (),
) -> TargetDryRunResult:
    """Build a Target SPI ``TargetDryRunResult`` using the shared Fabric planning rules."""
    items: list[_PlanItem] = []
    for a in artifacts:
        existing: str | None = None
        if existing_items:
            existing = _match_existing(
                existing_items,
                item_type=FABRIC_ITEM_TYPES.get(a.target_kind, a.target_kind),
                display_name=Path(a.workflow.replace("!", "/")).stem[:120],
                logical_id=None,
            )
        items.append(
            (
                a.workflow,
                a.target_kind,
                a.deployable,
                bool(a.metadata.get("runtime_ready")),
                existing,
            )
        )
    blockers, warnings, mutations, _ = _plan_items(
        items,
        approved_workspace=approved_destination,
        requested_workspace=requested_destination,
        item_noun="artifact",
    )
    return TargetDryRunResult(
        platform_id="fabric",
        provider_version=provider_version,
        allowed=not blockers,
        destination=requested_destination,
        blockers=tuple(blockers),
        warnings=tuple(warnings),
        planned_mutations=tuple(mutations),
    )