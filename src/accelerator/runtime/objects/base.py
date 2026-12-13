"""The object-store contract shared by the local-disk and Azure Blob implementations.

Keys are ``/``-separated relative names such as ``snapshots/<id>/0.yxmd``. Every
implementation validates keys before use, streams content instead of buffering whole
objects, and verifies SHA-256 digests on both write (``sha256=`` on ``put_file``) and read
(``sha256=`` on ``get_to_path``, plus the digest recorded at upload by remote stores).
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

CHUNK_BYTES = 1024 * 1024
MAX_KEY_LENGTH = 1024
MAX_KEY_SEGMENTS = 64
SHA256_METADATA = "sha256"
_SHA256_PATTERN = re.compile(r"[a-f0-9]{64}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class ObjectStoreError(OSError):
    """An object-store operation failed; subclasses ``OSError`` like a disk failure."""


class ObjectNotFoundError(ObjectStoreError, FileNotFoundError):
    """The requested object does not exist."""


class ObjectIntegrityError(ValueError):
    """Stored or transferred content does not match its recorded SHA-256 digest."""


@dataclass(frozen=True)
class ObjectInfo:
    """One stored object. ``sha256`` is the recorded digest when the store keeps one."""

    key: str
    size: int
    sha256: str | None = None
    modified: float = 0.0


def validate_key(key: str) -> str:
    """Return ``key`` unchanged, or raise ``ValueError`` for a name that could escape its root.

    Rejected: empty names, absolute names, backslashes, control characters, empty, ``.``,
    or ``..`` segments, segments ending in ``.`` or a space (which Windows silently strips),
    and names longer than Azure Blob Storage accepts.
    """
    if not isinstance(key, str) or not key:
        raise ValueError("Object key must be a non-empty string")
    if len(key) > MAX_KEY_LENGTH:
        raise ValueError("Object key is too long")
    if key.startswith("/") or "\\" in key or _CONTROL.search(key):
        raise ValueError("Object key must be a relative name without backslashes")
    segments = key.split("/")
    if len(segments) > MAX_KEY_SEGMENTS:
        raise ValueError("Object key has too many segments")
    for segment in segments:
        if segment in {"", ".", ".."} or segment.endswith((".", " ")):
            raise ValueError("Object key contains an empty or traversing segment")
    return key


def validate_prefix(prefix: str) -> str:
    """Validate a listing prefix: empty, or a valid key optionally ending in ``/``."""
    if prefix == "":
        return prefix
    validate_key(prefix.removesuffix("/"))
    return prefix


def require_sha256(value: str | None) -> str | None:
    if value is not None and not _SHA256_PATTERN.fullmatch(value):
        raise ValueError("SHA-256 digest must be 64 lowercase hexadecimal characters")
    return value


def file_digests(path: Path) -> tuple[str, bytes, int]:
    """Stream a file once and return its SHA-256 hex digest, raw MD5 digest, and size."""
    sha256 = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            sha256.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    return sha256.hexdigest(), md5.digest(), size


def write_verified(
    chunks: Iterable[bytes], destination: Path, expected_sha256: str | None
) -> tuple[str, int]:
    """Stream ``chunks`` into a temporary sibling, verify, then atomically replace.

    Nothing is left at ``destination`` unless the digest matches ``expected_sha256``.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.urandom(6).hex()}.partial")
    digest = hashlib.sha256()
    size = 0
    try:
        with temporary.open("xb") as output:
            for chunk in chunks:
                output.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        actual = digest.hexdigest()
        if expected_sha256 is not None and actual != expected_sha256:
            raise ObjectIntegrityError("Stored object does not match its SHA-256 digest")
        try:
            temporary.replace(destination)
        except PermissionError:
            # Windows refuses to replace a file another thread holds open; a concurrent
            # download of the same verified content is just as good.
            if not destination.is_file() or file_digests(destination)[0] != actual:
                raise
    finally:
        temporary.unlink(missing_ok=True)
    return actual, size


@runtime_checkable
class ObjectStore(Protocol):
    """Durable, shared storage for snapshots and publications."""

    @property
    def description(self) -> str:
        """A secret-free label for logs, such as the account URL and container."""
        ...

    def put_file(self, key: str, source: Path, *, sha256: str | None = None) -> ObjectInfo:
        """Upload ``source``; with ``sha256``, refuse a file that no longer matches it."""
        ...

    def put_bytes(self, key: str, data: bytes) -> ObjectInfo:
        """Store a small payload such as a manifest."""
        ...

    def get_to_path(self, key: str, destination: Path, *, sha256: str | None = None) -> ObjectInfo:
        """Download to ``destination`` atomically, verifying the expected/recorded digest."""
        ...

    def open_stream(self, key: str) -> BinaryIO:
        """Open a streaming reader; the caller closes it."""
        ...

    def read_bytes(self, key: str, *, max_bytes: int) -> bytes:
        """Read a small object, refusing one larger than ``max_bytes``."""
        ...

    def exists(self, key: str) -> bool: ...

    def sha256(self, key: str) -> str:
        """Return the object's SHA-256: the recorded digest, or one computed by streaming."""
        ...

    def delete_prefix(self, prefix: str) -> int:
        """Delete every object whose key starts with ``prefix``; return how many."""
        ...

    def list_prefix(self, prefix: str) -> Iterator[ObjectInfo]:
        """Yield every object whose key starts with ``prefix``."""
        ...

    def check(self) -> None:
        """Raise unless the store is reachable."""
        ...
