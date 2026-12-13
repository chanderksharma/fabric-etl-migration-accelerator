"""Object storage for snapshots and publications: local disk or Azure Blob Storage.

``object_store_from_settings`` returns ``None`` for the default local backend, in which
case the single-host code paths (files below the state directory) are used unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from accelerator.runtime.objects.base import (
    ObjectInfo,
    ObjectIntegrityError,
    ObjectNotFoundError,
    ObjectStore,
    ObjectStoreError,
    validate_key,
    validate_prefix,
)
from accelerator.runtime.objects.cache import ObjectCache
from accelerator.runtime.objects.local import LocalObjectStore
from accelerator.runtime.objects.publication_objects import PublicationObjects
from accelerator.runtime.objects.snapshot_objects import SnapshotObjects

if TYPE_CHECKING:
    from accelerator.settings import Settings

CACHE_DIRECTORY = "object-cache"

__all__ = [
    "CACHE_DIRECTORY",
    "LocalObjectStore",
    "ObjectCache",
    "ObjectInfo",
    "ObjectIntegrityError",
    "ObjectNotFoundError",
    "ObjectStore",
    "ObjectStoreError",
    "PublicationObjects",
    "SharedObjects",
    "SnapshotObjects",
    "object_store_from_settings",
    "validate_key",
    "validate_prefix",
]


@dataclass(frozen=True)
class SharedObjects:
    """A shared store plus this replica's bounded cache of materialized objects."""

    store: ObjectStore
    cache: ObjectCache
    snapshots: SnapshotObjects
    publications: PublicationObjects

    @classmethod
    def create(
        cls, store: ObjectStore, state_dir: Path, *, cache_dir: Path | None = None
    ) -> SharedObjects:
        # Absolute, so a cache path is never mistaken for a relative object key.
        cache = ObjectCache((cache_dir or state_dir / CACHE_DIRECTORY).resolve())
        return cls(store, cache, SnapshotObjects(store, cache), PublicationObjects(store, cache))


def object_store_from_settings(settings: Settings) -> ObjectStore | None:
    """The configured shared store, or ``None`` for local single-host storage."""
    if settings.object_backend == "local":
        return None
    from accelerator.runtime.objects.azure_blob import AzureBlobObjectStore

    return AzureBlobObjectStore.from_settings(settings)
