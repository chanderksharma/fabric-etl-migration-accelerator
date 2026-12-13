"""Azure Blob Storage object store for scaled-out API and worker replicas.

Authentication is either Microsoft Entra ID through ``DefaultAzureCredential`` (a managed
identity in Azure; set ``AZURE_CLIENT_ID`` for a user-assigned one) with
``ACCELERATOR_BLOB_ACCOUNT_URL``, or a connection string for development and Azurite.
Retries (exponential, ``retry_total``) and connection/read timeouts come from the SDK
pipeline. Each upload records the content SHA-256 as blob metadata and sends a
transactional MD5 per request plus the whole-blob ``Content-MD5`` property; every download
is re-hashed and compared with the expected or recorded SHA-256 before it is renamed into
place.

The Azure SDK is an optional dependency (``pip install "fabric-etl-migration-accelerator
[scale-out]"``) imported only by :meth:`AzureBlobObjectStore.from_settings`, so the class
itself can be exercised against an in-process fake container.
"""

from __future__ import annotations

import hashlib
import io
import logging
import threading
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol, cast

from accelerator.runtime.objects.base import (
    SHA256_METADATA,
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

if TYPE_CHECKING:
    from accelerator.settings import Settings

logger = logging.getLogger(__name__)

RETRY_TOTAL = 5
CONNECTION_TIMEOUT_SECONDS = 20
READ_TIMEOUT_SECONDS = 120
MAX_SINGLE_PUT_BYTES = 8 * 1024 * 1024
BLOCK_BYTES = 4 * 1024 * 1024
UPLOAD_CONCURRENCY = 4


class BlobProperties(Protocol):
    @property
    def size(self) -> int: ...

    @property
    def metadata(self) -> dict[str, str] | None: ...

    @property
    def last_modified(self) -> datetime | None: ...


class BlobListing(BlobProperties, Protocol):
    @property
    def name(self) -> str: ...


class BlobDownloader(Protocol):
    @property
    def properties(self) -> BlobProperties: ...

    def chunks(self) -> Iterator[bytes]: ...


class BlobAPI(Protocol):
    """The subset of ``azure.storage.blob.BlobClient`` this store uses."""

    def upload_blob(self, data: Any, **kwargs: Any) -> object: ...

    def download_blob(self, **kwargs: Any) -> BlobDownloader: ...

    def exists(self, **kwargs: Any) -> bool: ...

    def delete_blob(self, **kwargs: Any) -> None: ...

    def get_blob_properties(self, **kwargs: Any) -> BlobProperties: ...


class ContainerAPI(Protocol):
    """The subset of ``azure.storage.blob.ContainerClient`` this store uses."""

    def get_blob_client(self, blob: str) -> BlobAPI: ...

    def list_blobs(self, **kwargs: Any) -> Iterable[BlobListing]: ...

    def exists(self, **kwargs: Any) -> bool: ...

    def create_container(self, **kwargs: Any) -> object: ...


def _status(error: BaseException) -> int | None:
    """HTTP status of an ``azure.core.exceptions.HttpResponseError`` (or a test fake)."""
    status = getattr(error, "status_code", None)
    return status if isinstance(status, int) else None


class _ChunkReader(io.RawIOBase):
    """Expose a chunk iterator as a readable binary stream without buffering it all."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks
        self._pending = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer).cast("B")
        while not self._pending:
            try:
                self._pending = next(self._chunks)
            except StopIteration:
                return 0
        count = min(len(view), len(self._pending))
        view[:count] = self._pending[:count]
        self._pending = self._pending[count:]
        return count


class AzureBlobObjectStore:
    """Objects as block blobs in one private container."""

    def __init__(
        self,
        container: ContainerAPI,
        *,
        description: str,
        content_settings: Callable[..., object] | None = None,
    ) -> None:
        self._container = container
        self._description = description
        self._content_settings = content_settings
        self._ready = False
        self._lock = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Settings) -> AzureBlobObjectStore:
        """Connect with a managed identity (account URL) or a connection string."""
        try:
            from azure.storage.blob import BlobServiceClient, ContentSettings
        except ImportError as error:  # pragma: no cover - depends on the installed extra
            raise RuntimeError(
                "ACCELERATOR_OBJECT_BACKEND=azure-blob needs the scale-out extra: "
                'pip install "fabric-etl-migration-accelerator[scale-out]"'
            ) from error
        options: dict[str, Any] = {
            "retry_total": RETRY_TOTAL,
            "connection_timeout": CONNECTION_TIMEOUT_SECONDS,
            "read_timeout": READ_TIMEOUT_SECONDS,
            "max_single_put_size": MAX_SINGLE_PUT_BYTES,
            "max_block_size": BLOCK_BYTES,
        }
        if settings.blob_account_url:
            from azure.identity import DefaultAzureCredential

            service = BlobServiceClient(
                settings.blob_account_url,
                credential=DefaultAzureCredential(exclude_interactive_browser_credential=True),
                **options,
            )
            label = f"{settings.blob_account_url.rstrip('/')}/{settings.blob_container}"
        elif settings.blob_connection_string:
            service = BlobServiceClient.from_connection_string(
                settings.blob_connection_string, **options
            )
            # The account URL never carries the key; the connection string must not be logged.
            label = f"{service.url.rstrip('/')}/{settings.blob_container}"
        else:
            raise ValueError(
                "ACCELERATOR_OBJECT_BACKEND=azure-blob requires ACCELERATOR_BLOB_ACCOUNT_URL "
                "or ACCELERATOR_BLOB_CONNECTION_STRING"
            )
        container = cast(ContainerAPI, service.get_container_client(settings.blob_container))
        return cls(container, description=label, content_settings=ContentSettings)

    @property
    def description(self) -> str:
        return self._description

    def _ensure_container(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            try:
                if not self._container.exists():
                    self._container.create_container()
                    logger.info("Created blob container %s", self._description)
            except Exception as error:
                # Another replica created it first, or the identity may use but not create it.
                if _status(error) not in {403, 409}:
                    raise
            self._ready = True

    def _blob(self, key: str) -> BlobAPI:
        validate_key(key)
        self._ensure_container()
        return self._container.get_blob_client(key)

    def _upload(
        self, key: str, data: BinaryIO | bytes, sha256: str, md5: bytes, size: int
    ) -> ObjectInfo:
        options: dict[str, Any] = {
            "overwrite": True,
            "metadata": {SHA256_METADATA: sha256},
            "length": size,
            "validate_content": True,
            "max_concurrency": UPLOAD_CONCURRENCY,
        }
        if self._content_settings is not None:
            options["content_settings"] = self._content_settings(
                content_type="application/octet-stream", content_md5=bytearray(md5)
            )
        self._blob(key).upload_blob(data, **options)
        return ObjectInfo(key, size, sha256)

    def put_file(self, key: str, source: Path, *, sha256: str | None = None) -> ObjectInfo:
        require_sha256(sha256)
        validate_key(key)
        digest, md5, size = file_digests(source)
        if sha256 is not None and digest != sha256:
            raise ObjectIntegrityError("Source file changed before upload")
        with source.open("rb") as stream:
            return self._upload(key, stream, digest, md5, size)

    def put_bytes(self, key: str, data: bytes) -> ObjectInfo:
        validate_key(key)
        return self._upload(
            key,
            data,
            hashlib.sha256(data).hexdigest(),
            hashlib.md5(data, usedforsecurity=False).digest(),
            len(data),
        )

    def _download(self, key: str) -> BlobDownloader:
        try:
            return self._blob(key).download_blob(max_concurrency=1)
        except Exception as error:
            if _status(error) == 404:
                raise ObjectNotFoundError(f"Object not found: {key}") from error
            raise

    def get_to_path(self, key: str, destination: Path, *, sha256: str | None = None) -> ObjectInfo:
        require_sha256(sha256)
        downloader = self._download(key)
        properties = downloader.properties
        recorded = (properties.metadata or {}).get(SHA256_METADATA)
        if sha256 is not None and recorded is not None and recorded != sha256:
            raise ObjectIntegrityError(f"Object {key} records a different SHA-256 digest")
        digest, size = write_verified(downloader.chunks(), destination, sha256 or recorded)
        return ObjectInfo(key, size, digest, _timestamp(properties.last_modified))

    def open_stream(self, key: str) -> BinaryIO:
        reader = io.BufferedReader(_ChunkReader(self._download(key).chunks()))
        return cast(BinaryIO, reader)

    def read_bytes(self, key: str, *, max_bytes: int) -> bytes:
        downloader = self._download(key)
        if downloader.properties.size > max_bytes:
            raise ObjectIntegrityError(f"Object {key} exceeds {max_bytes} bytes")
        data = b"".join(downloader.chunks())
        recorded = (downloader.properties.metadata or {}).get(SHA256_METADATA)
        if recorded is not None and hashlib.sha256(data).hexdigest() != recorded:
            raise ObjectIntegrityError(f"Object {key} does not match its SHA-256 digest")
        return data

    def exists(self, key: str) -> bool:
        return bool(self._blob(key).exists())

    def sha256(self, key: str) -> str:
        try:
            properties = self._blob(key).get_blob_properties()
        except Exception as error:
            if _status(error) == 404:
                raise ObjectNotFoundError(f"Object not found: {key}") from error
            raise
        recorded = (properties.metadata or {}).get(SHA256_METADATA)
        if recorded is not None:
            return recorded
        digest = hashlib.sha256()
        for chunk in self._download(key).chunks():
            digest.update(chunk)
        return digest.hexdigest()

    def delete_prefix(self, prefix: str) -> int:
        if not validate_prefix(prefix):
            raise ValueError("Refusing to delete every object in the container")
        deleted = 0
        for info in list(self.list_prefix(prefix)):
            try:
                self._blob(info.key).delete_blob(delete_snapshots="include")
            except Exception as error:
                if _status(error) != 404:
                    raise
                continue
            deleted += 1
        return deleted

    def list_prefix(self, prefix: str) -> Iterator[ObjectInfo]:
        validate_prefix(prefix)
        self._ensure_container()
        for item in self._container.list_blobs(
            name_starts_with=prefix or None, include=["metadata"]
        ):
            try:
                validate_key(item.name)
            except ValueError:
                logger.warning("Ignoring blob with an unsafe name under %r", prefix)
                continue
            yield ObjectInfo(
                item.name,
                int(item.size or 0),
                (item.metadata or {}).get(SHA256_METADATA),
                _timestamp(item.last_modified),
            )

    def check(self) -> None:
        try:
            self._ensure_container()
            if not self._container.exists():
                raise ObjectStoreError(f"Blob container is unavailable: {self._description}")
        except ObjectStoreError:
            raise
        except Exception as error:
            raise ObjectStoreError(
                f"Blob storage is unreachable: {self._description} ({type(error).__name__})"
            ) from error


def _timestamp(value: datetime | None) -> float:
    return value.timestamp() if value is not None else 0.0
