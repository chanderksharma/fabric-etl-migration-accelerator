"""Collaborators and limits shared by the run services behind ``RunService``."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from accelerator.runtime.audit import AuditLog
from accelerator.runtime.db import StateConfig
from accelerator.runtime.objects import ObjectStore, SharedObjects
from accelerator.runtime.pool import ItemPool
from accelerator.runtime.repository import RunRepository
from accelerator.runtime.snapshots import SnapshotManager
from accelerator.runtime.store import RunStore
from etl_migration_core.intake.discovery import DiscoveryService
from etl_migration_core.pricing import PricingProviderRegistry, create_default_pricing_registry
from etl_migration_core.sources.defaults import create_default_registry
from etl_migration_core.sources.registry import SourceAdapterRegistry


@dataclass
class RunContext:
    """Mutable on purpose: ``RunService`` exposes the paths and limits as settable attributes."""

    root: Path
    artifact_root: Path
    item_timeout_seconds: float
    run_timeout_seconds: float
    max_queued: int
    min_free_bytes: int
    source_registry: SourceAdapterRegistry
    pricing_registry: PricingProviderRegistry
    store: RunStore
    repository: RunRepository
    snapshots: SnapshotManager
    audit: AuditLog
    items: ItemPool
    # The shared object store and this replica's cache; ``None`` keeps files on local disk.
    objects: SharedObjects | None = None

    @classmethod
    def create(
        cls,
        root: Path,
        artifact_root: Path | None,
        source_registry: SourceAdapterRegistry | None,
        pricing_registry: PricingProviderRegistry | None,
        *,
        item_timeout_seconds: float,
        run_timeout_seconds: float,
        max_parallel_items: int,
        max_queued: int,
        min_free_bytes: int,
        state: StateConfig | None = None,
        objects: ObjectStore | None = None,
        object_cache_dir: Path | None = None,
    ) -> RunContext:
        """Open the run store under ``root`` and wire the shared collaborators."""
        sources = source_registry or create_default_registry()
        store = RunStore(root, state=state)
        shared = (
            None
            if objects is None
            else SharedObjects.create(objects, root, cache_dir=object_cache_dir)
        )
        return cls(
            root=root,
            artifact_root=artifact_root or root.parent / "generated-fabric-workflows",
            item_timeout_seconds=item_timeout_seconds,
            run_timeout_seconds=run_timeout_seconds,
            max_queued=max_queued,
            min_free_bytes=min_free_bytes,
            source_registry=sources,
            pricing_registry=pricing_registry or create_default_pricing_registry(),
            store=store,
            repository=RunRepository(store),
            snapshots=SnapshotManager(
                root,
                store,
                DiscoveryService(source_registry=sources),
                sources,
                objects=shared.snapshots if shared else None,
            ),
            audit=AuditLog(store),
            items=ItemPool(max_parallel_items),
            objects=shared,
        )
