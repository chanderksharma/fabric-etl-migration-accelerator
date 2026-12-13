"""Upload content-addressed publications to the shared store and materialize them locally.

Key layout::

    publications/<run_id>/<digest>/<relative path>              each manifest-listed file
    publications/<run_id>/<digest>/publication-manifest.json    the manifest, written last

A publication is complete once its manifest exists. Its digest is the SHA-256 of the
canonical manifest, and every file is downloaded against the digest the manifest lists,
so the materialized tree, and the deterministic archive built from it, are byte-identical
to a local publication.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from accelerator.runtime.objects.base import (
    ObjectIntegrityError,
    ObjectNotFoundError,
    ObjectStore,
    validate_key,
)
from accelerator.runtime.objects.cache import ObjectCache
from accelerator.runtime.publication import (
    MANIFEST_NAME,
    PublicationManifest,
    manifest_bytes,
    manifest_digest,
)

MAX_MANIFEST_BYTES = 64 * 1024 * 1024


def publication_prefix(identity: str, digest: str) -> str:
    return validate_key(f"publications/{identity}/{digest}") + "/"


class PublicationObjects:
    """Shared-store side of ``PublicationService`` when the object backend is remote."""

    def __init__(self, store: ObjectStore, cache: ObjectCache) -> None:
        self.store = store
        self.cache = cache

    def parent(self, identity: str) -> Path:
        return self.cache.entry("publications", identity)

    def upload(self, identity: str, digest: str, root: Path, manifest: PublicationManifest) -> None:
        """Upload every listed file, then the manifest; skip an identical stored publication."""
        prefix = publication_prefix(identity, digest)
        encoded = manifest_bytes(manifest)
        manifest_key = prefix + MANIFEST_NAME
        if self.store.exists(manifest_key):
            try:
                if self.store.read_bytes(manifest_key, max_bytes=MAX_MANIFEST_BYTES) == encoded:
                    return
            except ObjectIntegrityError:
                pass
        for entry in manifest["files"]:
            relative = entry["path"]
            self.store.put_file(
                validate_key(prefix + relative),
                root.joinpath(*relative.split("/")),
                sha256=entry["sha256"],
            )
        self.store.put_bytes(manifest_key, encoded)

    def materialize(self, identity: str, digest: str) -> Path:
        """Return the local copy of a publication, downloading and verifying it if missing."""
        destination = self.parent(identity) / digest
        self.cache.touch(destination)
        if (destination / MANIFEST_NAME).is_file():
            return destination
        prefix = publication_prefix(identity, digest)
        try:
            content = self.store.read_bytes(prefix + MANIFEST_NAME, max_bytes=MAX_MANIFEST_BYTES)
            recorded = json.loads(content)
        except (ObjectNotFoundError, ObjectIntegrityError, UnicodeDecodeError) as error:
            raise ValueError("Artifact publication manifest is unavailable or invalid") from error
        except json.JSONDecodeError as error:
            raise ValueError("Artifact publication manifest is unavailable or invalid") from error
        if (
            not isinstance(recorded, dict)
            or recorded.get("version") != 1
            or recorded.get("run_id") != identity
            or manifest_digest(recorded) != digest
            or not isinstance(recorded.get("files"), list)
        ):
            raise ValueError("Artifact publication manifest does not match its identity")
        staging = self.cache.staging(self.parent(identity))
        try:
            for entry in recorded["files"]:
                if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                    raise ValueError("Artifact publication manifest is invalid")
                relative = entry["path"]
                digest_value = entry.get("sha256")
                try:
                    self.store.get_to_path(
                        validate_key(prefix + relative),
                        staging.joinpath(*relative.split("/")),
                        sha256=digest_value if isinstance(digest_value, str) else None,
                    )
                except (ObjectNotFoundError, ObjectIntegrityError) as error:
                    raise ValueError(
                        "Artifact publication has changed; refusing to overwrite it"
                    ) from error
            (staging / MANIFEST_NAME).write_bytes(content)
            shutil.rmtree(destination, ignore_errors=True)
            try:
                staging.rename(destination)
            except OSError:
                if not (destination / MANIFEST_NAME).is_file():
                    raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        self.cache.touch(destination)
        self.cache.maybe_prune()
        return destination

    def evict(self, identity: str, digest: str) -> None:
        shutil.rmtree(self.parent(identity) / digest, ignore_errors=True)
