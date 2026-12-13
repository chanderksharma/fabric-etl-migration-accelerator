"""Object store over a local directory, laid out exactly like the state directory.

``LocalObjectStore(state_dir)`` maps ``snapshots/<id>/<n><ext>`` and
``publications/<run>/<digest>/...`` onto the same paths the single-host accelerator has
always used. Writes go to a temporary sibling and are renamed into place.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO, cast

from accelerator.runtime.objects.base import (
    CHUNK_BYTES,
    ObjectInfo,
    ObjectIntegrityError,
    ObjectNotFoundError,
    ObjectStoreError,
    file_digests,
    require_sha256,
    validate_key,
    validate_prefix,
    write_verified,
)


def _read_chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            yield chunk


class LocalObjectStore:
    """Objects as regular files below ``root``; links anywhere on the path are refused."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def root(self) -> Path:
        return self._root

    @property
    def description(self) -> str:
        return f"local:{self._root}"

    def _path(self, key: str) -> Path:
        validate_key(key)
        path = self._root.joinpath(*key.split("/"))
        current = self._root
        for part in key.split("/"):
            current = current / part
            if current.is_symlink() or current.is_junction():
                raise ObjectStoreError(f"Object path contains a link: {key}")
        return path

    def put_file(self, key: str, source: Path, *, sha256: str | None = None) -> ObjectInfo:
        require_sha256(sha256)
        destination = self._path(key)
        digest, size = write_verified(_read_chunks(source), destination, sha256)
        return ObjectInfo(key, size, digest, destination.stat().st_mtime)

    def put_bytes(self, key: str, data: bytes) -> ObjectInfo:
        destination = self._path(key)
        digest, size = write_verified((data,), destination, None)
        return ObjectInfo(key, size, digest, destination.stat().st_mtime)

    def get_to_path(self, key: str, destination: Path, *, sha256: str | None = None) -> ObjectInfo:
        require_sha256(sha256)
        source = self._existing(key)
        modified = source.stat().st_mtime
        digest, size = write_verified(_read_chunks(source), destination, sha256)
        return ObjectInfo(key, size, digest, modified)

    def open_stream(self, key: str) -> BinaryIO:
        return cast(BinaryIO, self._existing(key).open("rb"))

    def read_bytes(self, key: str, *, max_bytes: int) -> bytes:
        source = self._existing(key)
        with source.open("rb") as stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ObjectIntegrityError(f"Object {key} exceeds {max_bytes} bytes")
        return data

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete_prefix(self, prefix: str) -> int:
        doomed = [info.key for info in self.list_prefix(prefix)]
        for key in doomed:
            self._path(key).unlink(missing_ok=True)
        if prefix.endswith("/"):
            directory = self._path(prefix.removesuffix("/"))
            if directory.is_dir():
                shutil.rmtree(directory, ignore_errors=True)
        return len(doomed)

    def list_prefix(self, prefix: str) -> Iterator[ObjectInfo]:
        validate_prefix(prefix)
        if not self._root.is_dir():
            return
        head, _, _tail = prefix.rpartition("/")
        start = self._path(head) if head else self._root
        if not start.is_dir() or start.is_symlink() or start.is_junction():
            return
        found: list[ObjectInfo] = []
        for current, directories, files in os.walk(start, followlinks=False):
            base = Path(current)
            directories[:] = [
                name
                for name in directories
                if not (base / name).is_symlink() and not (base / name).is_junction()
            ]
            for name in files:
                path = base / name
                if path.is_symlink() or name.endswith(".partial"):
                    continue
                key = path.relative_to(self._root).as_posix()
                if key.startswith(prefix):
                    stat = path.stat()
                    found.append(ObjectInfo(key, stat.st_size, None, stat.st_mtime))
        yield from sorted(found, key=lambda info: info.key)

    def check(self) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        if not os.access(self._root, os.W_OK):
            raise ObjectStoreError(f"Object store directory is not writable: {self._root}")

    def sha256(self, key: str) -> str:
        """Hash a stored object (local objects carry no separately recorded digest)."""
        return file_digests(self._existing(key))[0]

    def _existing(self, key: str) -> Path:
        path = self._path(key)
        if not path.is_file():
            raise ObjectNotFoundError(f"Object not found: {key}")
        return path
