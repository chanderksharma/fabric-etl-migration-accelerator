"""Upload staged snapshot files to the shared store and materialize them on any replica.

Key layout::

    snapshots/<snapshot_id>/<index><ext>             one staged workflow file
    snapshots/<snapshot_id>/<index><ext>/<relative>  each file of a staged IDMC directory
    snapshots/<snapshot_id>/<index><ext>.tree.json   that directory's manifest, written last

A file object is complete once it exists (block blobs commit atomically); a directory is
complete once its manifest exists. Materialization verifies every file's SHA-256 and the
directory's tree digest before renaming the copy into the replica cache.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from accelerator.runtime.identity import sha256_file
from accelerator.runtime.objects.base import (
    ObjectIntegrityError,
    ObjectNotFoundError,
    ObjectStore,
    validate_key,
)
from accelerator.runtime.objects.cache import ObjectCache

TREE_SUFFIX = ".tree.json"
MAX_TREE_MANIFEST_BYTES = 16 * 1024 * 1024
_SNAPSHOT_ID = re.compile(r"[a-f0-9]{64}")
_ITEM_NAME = re.compile(r"[0-9]+[^/\\]*")


def snapshot_key(snapshot_id: str, name: str) -> str:
    """Key of one staged item; refuses anything but ``snapshots/<sha256>/<index><ext>``."""
    if not _SNAPSHOT_ID.fullmatch(snapshot_id) or not _ITEM_NAME.fullmatch(name):
        raise ValueError("Snapshot object key is invalid")
    return validate_key(f"snapshots/{snapshot_id}/{name}")


def parse_snapshot_key(key: str) -> tuple[str, str]:
    parts = key.split("/")
    if len(parts) != 3 or parts[0] != "snapshots":
        raise ValueError("Snapshot object key is invalid")
    snapshot_key(parts[1], parts[2])
    return parts[1], parts[2]


class SnapshotObjects:
    """Shared-store side of ``SnapshotManager`` when the object backend is remote."""

    def __init__(self, store: ObjectStore, cache: ObjectCache) -> None:
        self.store = store
        self.cache = cache

    def folder(self, snapshot_id: str) -> Path:
        return self.cache.entry("snapshots", snapshot_id)

    def local_path(self, key: str) -> Path:
        parse_snapshot_key(key)
        return self.cache.path_for(key)

    def key_for(self, source_path: str) -> str:
        """Map a stored key or a cache path back to its validated key."""
        path = Path(source_path)
        if not path.is_absolute():
            key = source_path.replace("\\", "/")
        else:
            try:
                key = path.relative_to(self.cache.root).as_posix()
            except ValueError as error:
                raise ValueError("Snapshot file is outside the object cache") from error
        parse_snapshot_key(key)
        return key

    def upload(self, key: str, staged: Path, sha256: str) -> None:
        """Upload a staged file or directory unless an identical copy is already stored."""
        if staged.is_dir():
            manifest_key = key + TREE_SUFFIX
            if self.store.exists(manifest_key) and self._tree_digest(manifest_key) == sha256:
                return
            files = []
            for path in sorted(item for item in staged.rglob("*") if item.is_file()):
                relative = path.relative_to(staged).as_posix()
                info = self.store.put_file(f"{key}/{relative}", path)
                files.append({"path": relative, "size": info.size, "sha256": info.sha256})
            manifest = {"version": 1, "sha256": sha256, "files": files}
            self.store.put_bytes(manifest_key, json.dumps(manifest, sort_keys=True).encode("utf-8"))
            return
        if self.store.exists(key) and self.store.sha256(key) == sha256:
            return
        self.store.put_file(key, staged, sha256=sha256)

    def materialize(self, key: str, sha256: str) -> Path:
        """Return the verified local copy of ``key``, downloading it if it is missing."""
        destination = self.local_path(key)
        self.cache.touch(destination.parent)
        if destination.exists():
            return destination
        try:
            if self.store.exists(key):
                self.store.get_to_path(key, destination, sha256=sha256)
            else:
                self._materialize_tree(key, destination, sha256)
        except ObjectNotFoundError as error:
            raise ValueError(
                "Confirmed snapshot is missing from shared storage; review the selection again"
            ) from error
        except ObjectIntegrityError as error:
            raise ValueError("Confirmed snapshot changed; review the selection again") from error
        self.cache.maybe_prune()
        return destination

    def evict(self, key: str) -> None:
        path = self.local_path(key)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)

    def _tree_manifest(self, manifest_key: str) -> dict[str, object]:
        try:
            manifest = json.loads(
                self.store.read_bytes(manifest_key, max_bytes=MAX_TREE_MANIFEST_BYTES)
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ObjectIntegrityError("Snapshot directory manifest is invalid") from error
        if not isinstance(manifest, dict) or manifest.get("version") != 1:
            raise ObjectIntegrityError("Snapshot directory manifest is invalid")
        return manifest

    def _tree_digest(self, manifest_key: str) -> object:
        try:
            return self._tree_manifest(manifest_key).get("sha256")
        except ObjectIntegrityError:
            return None

    def _materialize_tree(self, key: str, destination: Path, sha256: str) -> None:
        manifest = self._tree_manifest(key + TREE_SUFFIX)
        files = manifest.get("files")
        if manifest.get("sha256") != sha256 or not isinstance(files, list):
            raise ObjectIntegrityError("Snapshot directory manifest does not match")
        staging = destination.with_name(f".{destination.name}.{os.urandom(6).hex()}.partial")
        try:
            staging.mkdir(parents=True)
            for entry in files:
                if not isinstance(entry, dict):
                    raise ObjectIntegrityError("Snapshot directory manifest is invalid")
                relative = str(entry.get("path", ""))
                digest = entry.get("sha256")
                validate_key(relative)
                self.store.get_to_path(
                    f"{key}/{relative}",
                    staging.joinpath(*relative.split("/")),
                    sha256=digest if isinstance(digest, str) else None,
                )
            if sha256_file(staging) != sha256:
                raise ObjectIntegrityError("Snapshot directory does not match its digest")
            try:
                staging.rename(destination)
            except OSError:
                if not destination.is_dir():
                    raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
