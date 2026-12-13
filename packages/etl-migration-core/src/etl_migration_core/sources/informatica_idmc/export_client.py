"""Bounded server-side acquisition of IDMC export packages."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import random
import re
import socket
import time
import uuid
import zipfile
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Protocol, TypeVar, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import ParseResult, quote, urlparse
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

from etl_migration_core.io.archive import InputRejectedError, validate_archive_entries
from etl_migration_core.io.limits import DiscoveryLimits

_CHUNK_BYTES = 1024 * 1024
_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_MAX_ZIP_ENTRIES = 10_000
_MAX_ZIP_COMPRESSION_RATIO = 100
_DEFAULT_MAX_PACKAGE_BYTES = 2 * 1024 * 1024 * 1024
_DEFAULT_MAX_UNCOMPRESSED_BYTES = 4 * 1024 * 1024 * 1024
_MAX_ERROR_DETAIL_CHARS = 200
_MAX_REDIRECTS = 5
_RETRYABLE_GET_STATUSES = frozenset({429, 500, 502, 503, 504})
_SENSITIVE_HEADERS = ("INFA-SESSION-ID", "Authorization", "Cookie")

Resolver = Callable[[str], Iterable[str]]


class IdmcExportError(RuntimeError):
    """Raised when an IDMC export job or package is invalid."""


class IdmcTransientError(IdmcExportError):
    """Raised by transports for retryable network failures such as timeouts."""


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """Minimal transport response used by the export client."""

    status: int
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True, slots=True)
class StreamedFileResponse:
    """Bounded streaming download response written directly to disk."""

    status: int
    headers: dict[str, str]
    size_bytes: int
    sha256: str
    error_body: bytes = b""


class _StatusResponse(Protocol):
    @property
    def status(self) -> int: ...

    @property
    def headers(self) -> dict[str, str]: ...


_ResponseT = TypeVar("_ResponseT", bound=_StatusResponse)


class HttpTransport(Protocol):
    """Injectable HTTP transport for IDMC API calls."""

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None = None,
    ) -> HttpResponse:
        """Execute one bounded HTTP request."""


@runtime_checkable
class StreamingHttpTransport(Protocol):
    """Optional streaming transport avoiding full-package RAM buffering."""

    def download_to_path(
        self,
        url: str,
        headers: dict[str, str],
        destination: Path,
        *,
        max_bytes: int,
    ) -> StreamedFileResponse:
        """Stream one HTTP GET response to disk while enforcing ``max_bytes``."""


@dataclass(frozen=True, slots=True)
class IdmcExportResult:
    """Persisted export package metadata."""

    job_id: str
    path: Path
    size_bytes: int
    sha256: str


def _read_bounded_stream(stream: object, max_bytes: int) -> bytes:
    """Read at most ``max_bytes`` from a file-like response object."""
    reader = getattr(stream, "read", None)
    if not callable(reader):
        raise IdmcExportError("IDMC HTTP stream is not readable")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = reader(min(_CHUNK_BYTES, max_bytes - total + 1))
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray)):
            raise IdmcExportError("IDMC HTTP stream returned non-bytes data")
        total += len(chunk)
        if total > max_bytes:
            raise IdmcExportError("IDMC export package exceeds the configured size limit")
        chunks.append(bytes(chunk))
    return b"".join(chunks)


def _system_resolver(host: str) -> tuple[str, ...]:
    """Resolve every address a host name maps to for outbound HTTPS."""
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return tuple(dict.fromkeys(str(info[4][0]) for info in infos))


def _origin(parsed: ParseResult) -> tuple[str, int]:
    return (parsed.hostname or "").casefold(), parsed.port or 443


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Follow only HTTPS redirects to vetted hosts and never leak the session cross-origin."""

    max_redirections = _MAX_REDIRECTS

    def __init__(self, allowed_hosts: Collection[str] | None, resolver: Resolver) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts
        self._resolver = resolver

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        target = urlparse(newurl)
        try:
            if (
                target.scheme != "https"
                or not target.hostname
                or target.username
                or target.password
            ):
                raise IdmcExportError("IDMC redirect to a non-HTTPS or credentialed URL rejected")
            try:
                _validate_host(target.hostname, self._allowed_hosts, self._resolver)
            except ValueError as error:
                raise IdmcExportError(f"IDMC redirect target rejected: {error}") from error
        except IdmcExportError:
            fp.close()
            raise
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _origin(target) != _origin(urlparse(req.full_url)):
            for name in _SENSITIVE_HEADERS:
                redirected.remove_header(name.capitalize())
        return redirected


class UrllibTransport:
    """Standard-library IDMC transport with explicit timeouts and bounded reads."""

    def __init__(
        self,
        timeout_seconds: int = 30,
        *,
        max_response_bytes: int = _DEFAULT_MAX_PACKAGE_BYTES,
        allowed_hosts: Collection[str] | None = None,
        resolver: Resolver | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self._opener: OpenerDirector = build_opener(
            _SafeRedirectHandler(allowed_hosts, resolver or _system_resolver)
        )

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None = None,
    ) -> HttpResponse:
        request = Request(url, data=body, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=self.timeout_seconds) as response:
                return HttpResponse(
                    status=response.status,
                    headers=dict(response.headers.items()),
                    body=_read_bounded_stream(response, self.max_response_bytes),
                )
        except HTTPError as error:
            return HttpResponse(
                status=error.code,
                headers=dict(error.headers.items()),
                body=error.read(64 * 1024),
            )
        except URLError as error:
            raise _url_error(error) from error
        except TimeoutError as error:
            raise IdmcTransientError("IDMC request timed out") from error

    def download_to_path(
        self,
        url: str,
        headers: dict[str, str],
        destination: Path,
        *,
        max_bytes: int,
    ) -> StreamedFileResponse:
        request = Request(url, method="GET", headers=headers)
        try:
            with self._opener.open(request, timeout=self.timeout_seconds) as response:
                digest = hashlib.sha256()
                total = 0
                with destination.open("wb") as target:
                    while True:
                        chunk = response.read(min(_CHUNK_BYTES, max_bytes - total + 1))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise IdmcExportError(
                                "IDMC export package exceeds the configured size limit"
                            )
                        target.write(chunk)
                        digest.update(chunk)
                return StreamedFileResponse(
                    status=response.status,
                    headers=dict(response.headers.items()),
                    size_bytes=total,
                    sha256=digest.hexdigest(),
                )
        except HTTPError as error:
            return StreamedFileResponse(
                status=error.code,
                headers=dict(error.headers.items()),
                size_bytes=0,
                sha256="",
                error_body=error.read(64 * 1024),
            )
        except URLError as error:
            raise _url_error(error) from error
        except TimeoutError as error:
            raise IdmcTransientError("IDMC request timed out") from error


def _url_error(error: URLError) -> IdmcExportError:
    if isinstance(error.reason, TimeoutError):
        return IdmcTransientError("IDMC request timed out")
    return IdmcExportError(f"IDMC request failed: {error.reason}")


def _non_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_reserved
        or address.is_unspecified
        or address.is_multicast
        or not address.is_global
    )


def _validate_host(
    hostname: str,
    allowed_hosts: Collection[str] | None,
    resolver: Resolver = _system_resolver,
) -> None:
    normalized = hostname.strip().casefold().rstrip(".")
    if allowed_hosts is not None:
        allowed = {host.strip().casefold() for host in allowed_hosts if host.strip()}
        if normalized not in allowed:
            raise ValueError("IDMC base API host is not in the configured allowlist")
        return
    if normalized in {"localhost", "localhost.localdomain"} or normalized.endswith(".localhost"):
        raise ValueError("IDMC base API URL cannot target a local host")
    try:
        literal = ipaddress.ip_address(normalized)
    except ValueError:
        literal = None
    if literal is not None:
        if _non_public(literal):
            raise ValueError("IDMC base API URL cannot target a private or loopback IP address")
        return
    try:
        resolved = tuple(resolver(normalized))
    except (OSError, UnicodeError) as error:
        raise ValueError("IDMC base API host could not be resolved") from error
    if not resolved:
        raise ValueError("IDMC base API host could not be resolved")
    for value in resolved:
        try:
            address = ipaddress.ip_address(value.split("%", 1)[0])
        except ValueError as error:
            raise ValueError("IDMC base API host resolved to an invalid address") from error
        if _non_public(address):
            raise ValueError(
                "IDMC base API host resolves to a private or loopback IP address"
            )


def _header(headers: Mapping[str, str], name: str) -> str | None:
    wanted = name.casefold()
    for key, value in headers.items():
        if key.casefold() == wanted:
            return value
    return None


def _retry_after_seconds(value: str | None) -> float | None:
    if value is None or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        return float(text)
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def _error_detail(body: bytes) -> str:
    return body.decode("utf-8", errors="replace")[:_MAX_ERROR_DETAIL_CHARS]


class IdmcExportClient:
    """Start, poll, download, and persist one IDMC export job."""

    def __init__(
        self,
        *,
        base_api_url: str,
        session_id: str,
        transport: HttpTransport | None = None,
        poll_interval_seconds: float = 2,
        max_polls: int = 60,
        max_package_bytes: int = _DEFAULT_MAX_PACKAGE_BYTES,
        max_uncompressed_bytes: int = _DEFAULT_MAX_UNCOMPRESSED_BYTES,
        max_zip_entries: int = _MAX_ZIP_ENTRIES,
        max_compression_ratio: int = _MAX_ZIP_COMPRESSION_RATIO,
        allowed_hosts: Collection[str] | None = None,
        resolver: Resolver | None = None,
        max_retries: int = 3,
        backoff_base_seconds: float = 1.0,
        max_backoff_seconds: float = 30.0,
        max_retry_after_seconds: float = 120.0,
        job_timeout_seconds: float | None = 3600.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        parsed = urlparse(base_api_url.rstrip("/"))
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("IDMC base API URL must be an HTTPS URL without credentials")
        host_resolver = resolver or _system_resolver
        _validate_host(parsed.hostname, allowed_hosts, host_resolver)
        if not session_id:
            raise ValueError("IDMC session ID is required")
        if max_polls < 1:
            raise ValueError("IDMC max polls must be positive")
        if max_package_bytes < 1:
            raise ValueError("IDMC package size limit must be positive")
        if max_uncompressed_bytes < 1:
            raise ValueError("IDMC uncompressed size limit must be positive")
        if max_zip_entries < 1:
            raise ValueError("IDMC ZIP entry limit must be positive")
        if max_compression_ratio < 1:
            raise ValueError("IDMC ZIP compression ratio limit must be positive")
        if max_retries < 0:
            raise ValueError("IDMC max retries cannot be negative")
        if job_timeout_seconds is not None and job_timeout_seconds <= 0:
            raise ValueError("IDMC job timeout must be positive")
        self.base_api_url = base_api_url.rstrip("/")
        self._session_id = session_id
        self._transport = transport or UrllibTransport(
            max_response_bytes=max_package_bytes,
            allowed_hosts=allowed_hosts,
            resolver=host_resolver,
        )
        self._poll_interval_seconds = max(0, poll_interval_seconds)
        self._max_polls = max_polls
        self._max_package_bytes = max_package_bytes
        self._max_uncompressed_bytes = max_uncompressed_bytes
        self._max_zip_entries = max_zip_entries
        self._max_compression_ratio = max_compression_ratio
        self._max_retries = max_retries
        self._backoff_base_seconds = max(0.0, backoff_base_seconds)
        self._max_backoff_seconds = max(0.0, max_backoff_seconds)
        self._max_retry_after_seconds = max(0.0, max_retry_after_seconds)
        self._job_timeout_seconds = job_timeout_seconds
        self._sleep = sleep
        self._clock = clock
        self._rng = rng or random.Random()
        self._deadline: float | None = None

    def export(
        self,
        *,
        object_ids: tuple[str, ...],
        destination: Path,
        job_name: str | None = None,
    ) -> IdmcExportResult:
        """Export up to 1000 IDMC objects and atomically persist the ZIP."""
        objects = tuple(dict.fromkeys(value.strip() for value in object_ids if value.strip()))
        if not objects:
            raise ValueError("At least one IDMC object ID is required")
        if len(objects) > 1000:
            raise ValueError("IDMC export supports at most 1000 objects per job")
        self._deadline = (
            self._clock() + self._job_timeout_seconds
            if self._job_timeout_seconds is not None
            else None
        )
        payload: dict[str, object] = {
            "objects": [
                {"id": identity, "includeDependencies": True}
                for identity in objects
            ]
        }
        if job_name:
            payload["name"] = job_name[:256]
        start = self._json_request(
            "POST",
            "/public/core/v3/export",
            json.dumps(payload).encode("utf-8"),
        )
        job_id = start.get("id")
        if not isinstance(job_id, str) or not _JOB_ID_PATTERN.fullmatch(job_id):
            raise IdmcExportError("IDMC export job ID was not returned or is invalid")
        encoded_job_id = quote(job_id, safe="")

        for attempt in range(self._max_polls):
            status = self._json_request(
                "GET",
                f"/public/core/v3/export/{encoded_job_id}",
            )
            status_value = status.get("status")
            status_record = status_value if isinstance(status_value, dict) else {}
            state = _normalized_state(status_record.get("state"))
            message = status_record.get("message")
            if state in {"SUCCESS", "SUCCESSFUL"}:
                break
            if state in {"FAILED", "CANCELLED", "CANCELED", "ERROR"}:
                detail = message if isinstance(message, str) and message else state
                raise IdmcExportError(
                    f"IDMC export {job_id} failed: {detail[:_MAX_ERROR_DETAIL_CHARS]}"
                )
            if attempt + 1 == self._max_polls:
                raise IdmcExportError(
                    f"IDMC export {job_id} did not complete after {self._max_polls} polls"
                )
            self._sleep_within_deadline(self._poll_interval_seconds)

        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(
            f".{destination.name}.{uuid.uuid4().hex}.tmp"
        )
        package_path = f"/public/core/v3/export/{encoded_job_id}/package"
        try:
            size_bytes, digest = self._download_package(package_path, temporary)
            reason = _zip_rejection_reason(
                temporary,
                max_entries=self._max_zip_entries,
                max_uncompressed_bytes=self._max_uncompressed_bytes,
                max_compression_ratio=self._max_compression_ratio,
            )
            if reason is not None:
                raise IdmcExportError(
                    f"IDMC export package is not a valid or safe ZIP archive: {reason}"
                )
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        return IdmcExportResult(
            job_id=job_id,
            path=destination,
            size_bytes=size_bytes,
            sha256=digest,
        )

    def _download_package(self, path: str, temporary: Path) -> tuple[int, str]:
        headers = self._headers(accept="application/zip")
        transport = self._transport
        if isinstance(transport, StreamingHttpTransport):
            streamed = self._send(
                "GET",
                path,
                lambda: transport.download_to_path(
                    f"{self.base_api_url}{path}",
                    headers,
                    temporary,
                    max_bytes=self._max_package_bytes,
                ),
            )
            if not 200 <= streamed.status < 300:
                raise IdmcExportError(
                    f"IDMC API GET {path} failed ({streamed.status}): "
                    f"{_error_detail(streamed.error_body)}"
                )
            return streamed.size_bytes, streamed.sha256
        package = self._request("GET", path, accept="application/zip")
        if len(package.body) > self._max_package_bytes:
            raise IdmcExportError("IDMC export package exceeds the configured size limit")
        temporary.write_bytes(package.body)
        return len(package.body), hashlib.sha256(package.body).hexdigest()

    def _headers(self, *, accept: str) -> dict[str, str]:
        return {
            "Accept": accept,
            "Content-Type": "application/json",
            "INFA-SESSION-ID": self._session_id,
            "User-Agent": "etl-fabric-accelerator",
        }

    def _json_request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
    ) -> dict[str, object]:
        response = self._request(method, path, body)
        try:
            parsed = json.loads(response.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise IdmcExportError("IDMC API returned invalid JSON") from error
        if not isinstance(parsed, dict):
            raise IdmcExportError("IDMC API returned an unexpected response")
        return parsed

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        accept: str = "application/json",
    ) -> HttpResponse:
        headers = self._headers(accept=accept)
        response = self._send(
            method,
            path,
            lambda: self._transport.request(
                method,
                f"{self.base_api_url}{path}",
                headers,
                body,
            ),
        )
        if not 200 <= response.status < 300:
            raise IdmcExportError(
                f"IDMC API {method} {path} failed ({response.status}): "
                f"{_error_detail(response.body)}"
            )
        return response

    def _send(
        self,
        method: str,
        path: str,
        call: Callable[[], _ResponseT],
    ) -> _ResponseT:
        """Run one call with bounded retries; only idempotent GETs retry 5xx and timeouts."""
        attempt = 0
        while True:
            self._check_deadline()
            try:
                response = call()
            except (IdmcTransientError, TimeoutError) as error:
                if method != "GET" or attempt >= self._max_retries:
                    raise IdmcTransientError(f"IDMC API {method} {path} timed out") from error
                delay = self._backoff(attempt)
            else:
                if not self._retryable(method, response.status) or attempt >= self._max_retries:
                    return response
                retry_after = _retry_after_seconds(_header(response.headers, "Retry-After"))
                delay = (
                    min(retry_after, self._max_retry_after_seconds)
                    if retry_after is not None
                    else self._backoff(attempt)
                )
            self._sleep_within_deadline(delay)
            attempt += 1

    @staticmethod
    def _retryable(method: str, status: int) -> bool:
        if status == 429:
            return True
        return method == "GET" and status in _RETRYABLE_GET_STATUSES

    def _backoff(self, attempt: int) -> float:
        ceiling = min(self._max_backoff_seconds, self._backoff_base_seconds * float(2**attempt))
        return ceiling / 2 + self._rng.uniform(0, ceiling / 2)

    def _check_deadline(self) -> None:
        if self._deadline is not None and self._clock() >= self._deadline:
            raise IdmcExportError("IDMC export exceeded the configured job deadline")

    def _sleep_within_deadline(self, seconds: float) -> None:
        if self._deadline is not None and self._clock() + seconds > self._deadline:
            raise IdmcExportError("IDMC export exceeded the configured job deadline")
        if seconds > 0:
            self._sleep(seconds)


def _normalized_state(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().replace(" ", "_").upper()


def _zip_rejection_reason(
    path: Path,
    *,
    max_entries: int,
    max_uncompressed_bytes: int,
    max_compression_ratio: int,
) -> str | None:
    """Return why a downloaded package is unsafe, or ``None`` when it is acceptable."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            try:
                validate_archive_entries(
                    path,
                    infos,
                    DiscoveryLimits(
                        max_archive_entries=max_entries,
                        max_archive_uncompressed_bytes=max_uncompressed_bytes,
                        max_compression_ratio=float(max_compression_ratio),
                    ),
                )
            except InputRejectedError as error:
                return f"{error.reason.value}: {error.detail}"
            total_uncompressed = 0
            for info in infos:
                if info.file_size < 0 or info.compress_size < 0:
                    return "invalid_archive: negative entry size"
                with archive.open(info, "r") as member:
                    member_bytes = 0
                    while chunk := member.read(_CHUNK_BYTES):
                        member_bytes += len(chunk)
                        total_uncompressed += len(chunk)
                        if total_uncompressed > max_uncompressed_bytes:
                            return "archive_size_limit: streamed expansion exceeds the limit"
                        if member_bytes > info.file_size or (
                            member_bytes > max(info.compress_size, 1) * max_compression_ratio
                        ):
                            return "archive_ratio_limit: streamed entry exceeds declared bounds"
            return None
    except zipfile.BadZipFile:
        return "invalid_archive: not a ZIP archive"
    except (RuntimeError, OSError, EOFError, zipfile.LargeZipFile) as error:
        return f"invalid_archive: {type(error).__name__}"
