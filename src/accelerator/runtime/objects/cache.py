"""Bounded per-replica cache of objects materialized from the shared store.

Layout below the cache root mirrors the object keys: ``snapshots/<snapshot_id>/...`` and
``publications/<run_id>/<digest>/...``. Each entry directory has a sibling
``.<name>.last-used`` marker touched on every use. :meth:`ObjectCache.prune` evicts
least-recently-used entries that have been idle for at least ``min_idle_seconds`` until
the cache fits ``max_bytes``, entries idle longer than ``max_idle_seconds``, and abandoned staging
directories. Every replica prunes its own cache at most once per ``PRUNE_INTERVAL_SECONDS``
after it stages or materializes something, and again during retention passes.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 2 * 1024**3
DEFAULT_MIN_IDLE_SECONDS = 30 * 60
DEFAULT_MAX_IDLE_SECONDS = 7 * 24 * 60 * 60
STALE_STAGING_SECONDS = 24 * 60 * 60
PRUNE_INTERVAL_SECONDS = 5 * 60
MARKER = ".last-used"
STAGING_PREFIX = ".staging-"


@dataclass(frozen=True)
class PruneReport:
    entries_deleted: int = 0
    bytes_freed: int = 0


@dataclass(frozen=True)
class _Entry:
    path: Path
    size: int
    last_used: float


def _marker(entry: Path) -> Path:
    return entry.with_name(f".{entry.name}{MARKER}")


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _tree_size(path: Path) -> int:
    total = 0
    for current, directories, files in os.walk(path, followlinks=False):
        base = Path(current)
        directories[:] = [name for name in directories if not _linked(base / name)]
        for name in files:
            item = base / name
            if not item.is_symlink():
                total += item.stat().st_size
    return total


class ObjectCache:
    """Local copies of shared objects; safe to delete at any time between uses."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
        max_idle_seconds: float = DEFAULT_MAX_IDLE_SECONDS,
    ) -> None:
        self.root = root
        self.max_bytes = max_bytes
        self.min_idle_seconds = min_idle_seconds
        self.max_idle_seconds = max_idle_seconds
        self._lock = threading.Lock()
        self._last_prune = time.monotonic()

    def path_for(self, key: str) -> Path:
        """Local path of an (already validated) object key."""
        return self.root.joinpath(*key.split("/"))

    def entry(self, *parts: str) -> Path:
        return self.root.joinpath(*parts)

    def touch(self, entry: Path) -> None:
        """Record a use of ``entry`` so pruning keeps it.

        The marker is a sibling file, so an entry's own tree (a publication, say) is never
        changed by bookkeeping.
        """
        try:
            entry.parent.mkdir(parents=True, exist_ok=True)
            marker = _marker(entry)
            marker.touch(exist_ok=True)
            os.utime(marker)
        except OSError:
            logger.debug("Could not touch object cache entry %s", entry, exc_info=True)

    def staging(self, parent: Path) -> Path:
        """A fresh private staging directory that pruning removes if it is abandoned."""
        parent.mkdir(parents=True, exist_ok=True)
        path = parent / f"{STAGING_PREFIX}{os.urandom(8).hex()}"
        path.mkdir()
        return path

    def maybe_prune(self) -> None:
        """Prune at most once per interval; never blocks a caller behind another pruner."""
        if time.monotonic() - self._last_prune < PRUNE_INTERVAL_SECONDS:
            return
        if not self._lock.acquire(blocking=False):
            return
        try:
            self._last_prune = time.monotonic()
            self._prune_locked(None)
        except OSError:
            logger.warning("Object cache pruning failed", exc_info=True)
        finally:
            self._lock.release()

    def prune(self, *, live_snapshots: set[str] | None = None) -> PruneReport:
        """Evict idle, oversized, and (when ``live_snapshots`` is given) deleted entries."""
        with self._lock:
            self._last_prune = time.monotonic()
            return self._prune_locked(live_snapshots)

    def _entries(self) -> Iterator[_Entry]:
        snapshots = self.root / "snapshots"
        publications = self.root / "publications"
        candidates: list[Path] = []
        if snapshots.is_dir() and not _linked(snapshots):
            candidates.extend(snapshots.iterdir())
        if publications.is_dir() and not _linked(publications):
            for run in publications.iterdir():
                if run.is_dir() and not _linked(run):
                    candidates.extend(run.iterdir())
        for path in candidates:
            if not path.is_dir() or _linked(path):
                continue
            marker = _marker(path)
            last_used = marker.stat().st_mtime if marker.is_file() else path.stat().st_mtime
            yield _Entry(path, _tree_size(path), last_used)

    def _prune_locked(self, live_snapshots: set[str] | None) -> PruneReport:
        if not self.root.is_dir():
            return PruneReport()
        now = time.time()
        entries = sorted(self._entries(), key=lambda entry: entry.last_used)
        total = sum(entry.size for entry in entries)
        victims: list[_Entry] = []
        for entry in entries:
            idle = now - entry.last_used
            staging = entry.path.name.startswith(STAGING_PREFIX)
            deleted_snapshot = (
                live_snapshots is not None
                and entry.path.parent.name == "snapshots"
                and entry.path.parent.parent == self.root
                and not staging
                and entry.path.name not in live_snapshots
            )
            if (
                (staging and idle > STALE_STAGING_SECONDS)
                or (not staging and idle > self.max_idle_seconds)
                or (not staging and idle > self.min_idle_seconds and total > self.max_bytes)
                or (deleted_snapshot and idle > self.min_idle_seconds)
            ):
                victims.append(entry)
                total -= entry.size
        for victim in victims:
            shutil.rmtree(victim.path, ignore_errors=True)
            _marker(victim.path).unlink(missing_ok=True)
        report = PruneReport(len(victims), sum(victim.size for victim in victims))
        if victims:
            logger.info(
                "Object cache pruned %d entries (%d bytes)",
                report.entries_deleted,
                report.bytes_freed,
            )
        return report

    def size(self) -> int:
        return sum(entry.size for entry in self._entries())
