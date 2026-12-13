"""Retention for the shared object store and the per-replica object cache.

The relational retention pass deletes run and snapshot rows; this sweep then deletes the
objects nothing references any more. Objects are uploaded before their row is committed,
so only groups whose newest object is older than ``grace_seconds`` are eligible: a preview
or publication in flight on another replica is never swept.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from accelerator.runtime.objects.base import ObjectInfo, ObjectStore
from accelerator.runtime.objects.cache import PruneReport
from accelerator.runtime.publication import MANIFEST_NAME

if TYPE_CHECKING:
    from accelerator.runtime.objects import SharedObjects
    from accelerator.runtime.store import GarbageReport

STALE_OBJECT_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class SweepReport:
    objects_deleted: int = 0
    bytes_freed: int = 0


def live_ids(
    connection: Callable[[], AbstractContextManager[Any]],
) -> tuple[set[str], set[str]]:
    """Snapshot IDs and run IDs that still exist in the state store."""
    with connection() as handle:
        snapshot_rows = handle.execute("SELECT id FROM snapshots").fetchall()
        run_rows = handle.execute("SELECT id FROM runs").fetchall()
    return {str(row["id"]) for row in snapshot_rows}, {str(row["id"]) for row in run_rows}


def _groups(store: ObjectStore, prefix: str, depth: int) -> dict[str, list[ObjectInfo]]:
    groups: dict[str, list[ObjectInfo]] = defaultdict(list)
    for info in store.list_prefix(prefix):
        parts = info.key.split("/")
        if len(parts) > depth:
            groups["/".join(parts[:depth]) + "/"].append(info)
    return groups


def sweep_objects(
    store: ObjectStore,
    live_snapshots: set[str],
    live_runs: set[str],
    *,
    dry_run: bool,
    grace_seconds: float = STALE_OBJECT_SECONDS,
    now: float | None = None,
) -> SweepReport:
    """Delete snapshot objects without a snapshot row, publications without a run row, and
    publications whose upload never completed (no manifest)."""
    cutoff = (time.time() if now is None else now) - grace_seconds
    doomed: list[tuple[str, list[ObjectInfo]]] = []
    for prefix, objects in _groups(store, "snapshots/", 2).items():
        snapshot = prefix.split("/")[1]
        if snapshot not in live_snapshots and max(o.modified for o in objects) < cutoff:
            doomed.append((prefix, objects))
    for prefix, objects in _groups(store, "publications/", 3).items():
        run = prefix.split("/")[1]
        complete = any(o.key == prefix + MANIFEST_NAME for o in objects)
        if (run not in live_runs or not complete) and max(o.modified for o in objects) < cutoff:
            doomed.append((prefix, objects))
    deleted = sum(len(objects) for _prefix, objects in doomed)
    freed = sum(o.size for _prefix, objects in doomed for o in objects)
    if not dry_run:
        deleted = sum(store.delete_prefix(prefix) for prefix, _objects in doomed)
    return SweepReport(deleted, freed)


def collect_object_garbage(
    shared: SharedObjects,
    connection: Callable[[], AbstractContextManager[Any]],
    report: GarbageReport,
    *,
    dry_run: bool,
) -> GarbageReport:
    """Follow a relational retention pass with the object sweep and a cache prune."""
    snapshots, runs = live_ids(connection)
    sweep = sweep_objects(shared.store, snapshots, runs, dry_run=dry_run)
    pruned = PruneReport() if dry_run else shared.cache.prune(live_snapshots=snapshots)
    return report.model_copy(
        update={
            "objects_deleted": sweep.objects_deleted,
            "object_cache_entries_deleted": pruned.entries_deleted,
            "bytes_freed": report.bytes_freed + sweep.bytes_freed + pruned.bytes_freed,
        }
    )
