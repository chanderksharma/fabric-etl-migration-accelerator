# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Standard-library-only Microsoft Fabric REST client.

The Python counterpart of ``scripts/FabricApi.psm1`` (transport) and the resource helpers of
``scripts/FabricDeployment.psm1``. It implements the behaviour described in
``docs/Architecture/fabric-rest-client-contract.md`` and is replayed against the same
language-neutral vectors as the PowerShell client
(``tests/fixtures/characterization/fabric-rest-sequences.json``).

The FEMA deployment bundle ships this file as ``scripts/fabric_rest.py`` and
``notebooks/Deploy_FEMA.ipynb`` loads it from the staged bundle, so it must keep running on
the Fabric notebook runtime without third-party packages.

Bearer tokens are only sent to ``https://api.fabric.microsoft.com`` and
``https://api.powerbi.com``; they are never logged, and an echoed token is redacted from
error messages.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

__all__ = [
    "ALLOWED_REQUEST_HOSTS",
    "DEFAULT_RETRY_AFTER_SECONDS",
    "DEFAULT_TIMEOUT_SECONDS",
    "FABRIC_API",
    "IDEMPOTENT_RETRY_STATUSES",
    "MAX_ATTEMPTS",
    "MAX_LRO_POLLS",
    "MAX_RETRY_AFTER_SECONDS",
    "MUTATION_RETRY_STATUSES",
    "FabricClient",
    "FabricRestError",
    "HttpResponse",
    "assert_fabric_guid",
    "format_error_body",
    "header_value",
    "is_fabric_guid",
    "resolve_operation_url",
    "retry_after_seconds",
    "urllib_transport",
]

FABRIC_API = "https://api.fabric.microsoft.com/v1"
FABRIC_HOST = "api.fabric.microsoft.com"
POWER_BI_HOST = "api.powerbi.com"
ALLOWED_REQUEST_HOSTS = frozenset({FABRIC_HOST, POWER_BI_HOST})
DEFAULT_TIMEOUT_SECONDS = 60
MAX_ATTEMPTS = 6
MAX_LRO_POLLS = 120
MAX_RETRY_AFTER_SECONDS = 60
DEFAULT_RETRY_AFTER_SECONDS = 5
MAX_ERROR_BODY_LENGTH = 1000
MIN_REDACTED_TOKEN_LENGTH = 8
# GET is idempotent, so transient server errors are retried. Mutations are retried only on
# 429/503, which Fabric guarantees were not applied, to avoid duplicate creates.
IDEMPOTENT_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MUTATION_RETRY_STATUSES = frozenset({429, 503})
SUCCEEDED_STATES = frozenset({"Succeeded", "Completed"})
FAILED_STATES = frozenset({"Failed", "Cancelled", "Deduped"})

_METHODS = frozenset({"GET", "POST", "PATCH", "PUT", "DELETE"})
_SKILL_PATTERN = re.compile(r"[a-z0-9-]+")
_OPERATION_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]+")
_GUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_EMPTY_GUID = "00000000-0000-0000-0000-000000000000"
_HTTP_DATE_PATTERN = re.compile(
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), (?P<day>[0-9]{2}) "
    r"(?P<month>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (?P<year>[0-9]{4}) "
    r"(?P<hour>[0-9]{2}):(?P<minute>[0-9]{2}):(?P<second>[0-9]{2}) GMT"
)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_LOGGER = logging.getLogger(__name__)


class FabricRestError(RuntimeError):
    """A Fabric REST call failed; ``status`` is the HTTP status when one was received."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class HttpResponse(NamedTuple):
    """One raw HTTP response returned by a transport."""

    status: int
    headers: Mapping[str, Any]
    body: bytes


Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], HttpResponse]


def header_value(headers: Mapping[str, Any], name: str) -> str | None:
    """Return the first value of a header, matching the name case-insensitively."""
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() != wanted:
            continue
        if isinstance(value, list | tuple):
            return str(value[0]) if value else None
        return None if value is None else str(value)
    return None


def retry_after_seconds(value: str | None, now: float) -> int:
    """Bound a Retry-After header (delta-seconds or IMF-fixdate HTTP-date) to 1..60 seconds.

    Missing, zero, past, fractional, or unparseable values fall back to 5 seconds.
    ``now`` is the current time as POSIX seconds.
    """
    text = (value or "").strip()
    if text and text.isascii() and text.isdigit():
        seconds = int(text)
        if seconds <= 0:
            return DEFAULT_RETRY_AFTER_SECONDS
        return min(seconds, MAX_RETRY_AFTER_SECONDS)
    match = _HTTP_DATE_PATTERN.fullmatch(text)
    if match is not None:
        try:
            target = datetime(
                int(match["year"]),
                _MONTHS.index(match["month"]) + 1,
                int(match["day"]),
                int(match["hour"]),
                int(match["minute"]),
                int(match["second"]),
                tzinfo=UTC,
            )
        except ValueError:
            return DEFAULT_RETRY_AFTER_SECONDS
        seconds = math.ceil(target.timestamp() - now)
        if seconds > 0:
            return min(seconds, MAX_RETRY_AFTER_SECONDS)
    return DEFAULT_RETRY_AFTER_SECONDS


def resolve_operation_url(location: str | None, operation_id: str | None) -> str:
    """Return the canonical long-running-operation URL for a 202 response.

    ``x-ms-operation-id`` wins over ``Location``; a Location must resolve to
    ``https://api.fabric.microsoft.com`` on the default port without user info.
    """
    if operation_id is not None and operation_id.strip():
        if _OPERATION_ID_PATTERN.fullmatch(operation_id) is None:
            raise FabricRestError(
                f"Fabric returned an invalid x-ms-operation-id header: {operation_id}"
            )
        return f"{FABRIC_API}/operations/{operation_id}"
    if location is not None and location.strip():
        resolved = urllib.parse.urljoin(f"https://{FABRIC_HOST}", location)
        parts = urllib.parse.urlsplit(resolved)
        try:
            port = parts.port
        except ValueError:
            port = -1
        if (
            parts.scheme != "https"
            or (parts.hostname or "") != FABRIC_HOST
            or port not in (None, 443)
            or parts.username is not None
            or parts.password is not None
        ):
            raise FabricRestError(
                f"Refusing to poll Fabric LRO Location outside https://{FABRIC_HOST}: {resolved}"
            )
        return urllib.parse.urlunsplit(
            ("https", FABRIC_HOST, parts.path or "/", parts.query, parts.fragment)
        )
    raise FabricRestError("Fabric returned 202 without a Location or x-ms-operation-id header")


def format_error_body(text: str, token: str | None = None) -> str:
    """Redact an echoed bearer token and truncate an error body to 1000 characters."""
    if not text:
        return ""
    if token is not None and len(token) >= MIN_REDACTED_TOKEN_LENGTH:
        text = text.replace(token, "[REDACTED]")
    if len(text) <= MAX_ERROR_BODY_LENGTH:
        return text
    return text[:MAX_ERROR_BODY_LENGTH] + "..."


def is_fabric_guid(value: str | None) -> bool:
    """Return whether ``value`` is a canonical, non-empty 8-4-4-4-12 GUID."""
    return value is not None and _GUID_PATTERN.fullmatch(value) is not None and value != _EMPTY_GUID


def assert_fabric_guid(name: str, value: str | None) -> None:
    """Raise when ``value`` is not a canonical, non-empty GUID."""
    if not is_fabric_guid(value):
        suffix = f": {value}" if value else ""
        raise FabricRestError(f"{name} must be a non-empty GUID{suffix}")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Surface 3xx responses instead of following them with the bearer token."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def urllib_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    data: bytes | None,
    timeout: float,
) -> HttpResponse:
    """Send one request with urllib: no redirects, the given timeout, errors as responses."""
    opener = urllib.request.build_opener(_NoRedirectHandler)
    request = urllib.request.Request(url, data=data, headers=dict(headers), method=method)
    try:
        with opener.open(request, timeout=timeout) as response:
            return HttpResponse(
                int(response.status), dict(response.headers.items()), response.read()
            )
    except urllib.error.HTTPError as error:
        try:
            body = error.read()
        finally:
            error.close()
        error_headers = dict(error.headers.items()) if error.headers is not None else {}
        return HttpResponse(int(error.code), error_headers, body)


def _same_collection(first: urllib.parse.SplitResult, second: urllib.parse.SplitResult) -> bool:
    def key(parts: urllib.parse.SplitResult) -> tuple[str, str, int | None, str]:
        try:
            port = parts.port
        except ValueError:
            port = -1
        if port == 443:
            port = None
        return (parts.scheme.lower(), (parts.hostname or "").lower(), port, parts.path)

    return key(first) == key(second)


class FabricClient:
    """Fabric REST client with bounded retries, bounded LRO polling and safe pagination.

    ``transport``, ``sleep`` and ``clock`` are injectable for tests. ``token`` may be a
    string or a zero-argument callable returning a fresh token for every request.
    """

    def __init__(
        self,
        token: str | Callable[[], str],
        *,
        skill_name: str = "onelake-catalog-cli",
        transport: Transport | None = None,
        sleep: Callable[[float], Any] = time.sleep,
        clock: Callable[[], float] = time.time,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_attempts: int = MAX_ATTEMPTS,
        max_polls: int = MAX_LRO_POLLS,
        logger: logging.Logger | None = None,
    ) -> None:
        if _SKILL_PATTERN.fullmatch(skill_name) is None:
            raise ValueError(f"Invalid Fabric skill name: {skill_name!r}")
        if max_attempts < 1 or max_polls < 1:
            raise ValueError("max_attempts and max_polls must be positive")
        self._token = token
        self._skill_name = skill_name
        self._transport = transport or urllib_transport
        self._sleep = sleep
        self._clock = clock
        self._timeout = timeout
        self._max_attempts = max_attempts
        self._max_polls = max_polls
        self._logger = logger or _LOGGER

    def _resolve_token(self, override: str | None) -> str:
        token = override if override is not None else self._token
        value = token() if callable(token) else token
        if not value:
            raise FabricRestError("A Fabric access token is required")
        return value

    def _telemetry_skill(self, skill_name: str | None) -> str:
        override = os.environ.get("FABRIC_SKILL_TELEMETRY_OVERRIDE", "")
        if _SKILL_PATTERN.fullmatch(override):
            return override
        skill = skill_name or self._skill_name
        if _SKILL_PATTERN.fullmatch(skill) is None:
            raise ValueError(f"Invalid Fabric skill name: {skill!r}")
        return skill

    @staticmethod
    def _check_request_url(url: str) -> None:
        parts = urllib.parse.urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            port = -1
        if (
            parts.scheme != "https"
            or (parts.hostname or "") not in ALLOWED_REQUEST_HOSTS
            or port not in (None, 443)
            or parts.username is not None
            or parts.password is not None
        ):
            hosts = ", ".join(f"https://{host}" for host in sorted(ALLOWED_REQUEST_HOSTS))
            raise FabricRestError(f"Refusing to send a Fabric token outside {hosts}: {url}")

    def request(
        self,
        method: str,
        url: str,
        *,
        body: Any = None,
        raw_bytes: bytes | None = None,
        content_type: str | None = None,
        poll_lro: bool = True,
        fetch_result: bool = False,
        token: str | None = None,
        skill_name: str | None = None,
    ) -> Any:
        """Call Fabric REST and return the parsed JSON body (``None`` when empty).

        GET is retried on 429/500/502/503/504 and other methods on 429/503, at most six
        attempts in total. A 202 is polled (unless ``poll_lro`` is false) for at most 120
        polls; ``fetch_result`` then reads ``<operation>/result`` after ``Succeeded``.
        """
        verb = method.upper()
        if verb not in _METHODS:
            raise ValueError(f"Unsupported HTTP method: {method}")
        if body is not None and raw_bytes is not None:
            raise ValueError("Pass either body or raw_bytes, not both")
        self._check_request_url(url)
        bearer = self._resolve_token(token)
        headers = {
            "Authorization": f"Bearer {bearer}",
            "x-ms-fabric-skill": self._telemetry_skill(skill_name),
        }
        data: bytes | None = None
        if raw_bytes is not None:
            data = raw_bytes
            headers["Content-Type"] = content_type or "application/octet-stream"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif verb == "POST":
            headers["Content-Length"] = "0"

        retryable = IDEMPOTENT_RETRY_STATUSES if verb == "GET" else MUTATION_RETRY_STATUSES
        response = self._send(verb, url, headers, data)
        for _attempt in range(1, self._max_attempts):
            if response.status not in retryable:
                break
            delay = retry_after_seconds(
                header_value(response.headers, "Retry-After"), self._clock()
            )
            self._logger.info(
                "Fabric %s %s returned %s; retrying in %s s", verb, url, response.status, delay
            )
            self._sleep(delay)
            response = self._send(verb, url, headers, data)

        text = response.body.decode("utf-8", errors="replace")
        if not 200 <= response.status < 300:
            detail = format_error_body(text, bearer)
            raise FabricRestError(
                f"Fabric request failed ({response.status}): {detail}", response.status
            )

        if response.status == 202 and poll_lro:
            return self._poll(response, bearer, skill_name, fetch_result=fetch_result)
        if not text.strip():
            return None
        return json.loads(text)

    def _send(
        self, method: str, url: str, headers: Mapping[str, str], data: bytes | None
    ) -> HttpResponse:
        try:
            response = self._transport(method, url, headers, data, self._timeout)
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise FabricRestError(f"Fabric request {method} {url} failed: {reason}") from error
        self._logger.debug("Fabric %s %s -> %s", method, url, response.status)
        return response

    def _poll(
        self, accepted: HttpResponse, bearer: str, skill_name: str | None, *, fetch_result: bool
    ) -> Any:
        operation_url = resolve_operation_url(
            header_value(accepted.headers, "Location"),
            header_value(accepted.headers, "x-ms-operation-id"),
        )
        interval = retry_after_seconds(header_value(accepted.headers, "Retry-After"), self._clock())
        operation: Any = None
        status: Any = None
        for _poll in range(self._max_polls):
            self._sleep(interval)
            operation = self.request("GET", operation_url, token=bearer, skill_name=skill_name)
            status = operation.get("status") if isinstance(operation, dict) else None
            if status in SUCCEEDED_STATES:
                break
            if status in FAILED_STATES:
                detail = format_error_body(json.dumps(operation, separators=(",", ":")), bearer)
                raise FabricRestError(f"Fabric operation ended in {status}: {detail}")
        if status not in SUCCEEDED_STATES:
            raise FabricRestError(f"Fabric operation timed out in status '{status or ''}'")
        if fetch_result and status == "Succeeded":
            return self.request(
                "GET", f"{operation_url}/result", token=bearer, skill_name=skill_name
            )
        return operation

    def iter_collection(
        self,
        url: str,
        *,
        skill_name: str | None = None,
        resource_label: str = "",
        require_display_name: bool = False,
    ) -> Iterator[dict[str, Any]]:
        """Yield every entry of a paginated collection.

        ``continuationUri`` is followed only when it is an absolute https URL for the same
        collection path without user info and has not been visited before.
        """
        label = f"{resource_label} " if resource_label else ""
        entry_label = label or "collection "
        collection = urllib.parse.urlsplit(url)
        visited: set[str] = set()
        next_url: str | None = url
        while next_url and next_url.strip():
            page_parts = urllib.parse.urlsplit(next_url)
            if (
                page_parts.scheme != "https"
                or not page_parts.netloc
                or page_parts.username is not None
                or not _same_collection(page_parts, collection)
                or next_url in visited
            ):
                raise FabricRestError(f"Fabric returned an invalid or repeated {label}page URI")
            visited.add(next_url)
            page = self.request("GET", next_url, skill_name=skill_name)
            if not isinstance(page, dict) or not isinstance(page.get("value"), list):
                raise FabricRestError(f"Fabric returned an invalid {label}collection")
            for entry in page["value"]:
                if require_display_name and (
                    not isinstance(entry, dict)
                    or not isinstance(entry.get("displayName"), str)
                    or not entry["displayName"].strip()
                ):
                    raise FabricRestError(
                        f"Fabric returned a {entry_label}entry without a display name"
                    )
                yield entry
            continuation = page.get("continuationUri")
            next_url = continuation if isinstance(continuation, str) else None

    def list_collection(self, url: str, **options: Any) -> list[dict[str, Any]]:
        """Return every entry of a paginated collection (see :meth:`iter_collection`)."""
        return list(self.iter_collection(url, **options))

    def _find_by_name(
        self, workspace_id: str, collection: str, display_name: str, skill_name: str | None
    ) -> list[dict[str, Any]]:
        url = f"{FABRIC_API}/workspaces/{workspace_id}/{collection}"
        return [
            item
            for item in self.iter_collection(url, skill_name=skill_name)
            if item.get("displayName") == display_name
        ]

    def resolve_or_create_folder(self, workspace_id: str, folder_path: str) -> str | None:
        """Resolve or create a '/'-separated workspace folder path; return its ID."""
        segments = [s.strip() for s in folder_path.replace("\\", "/").split("/") if s.strip()]
        if not segments:
            return None
        folders = self.list_collection(f"{FABRIC_API}/workspaces/{workspace_id}/folders")
        parent_id: str | None = None
        for segment in segments:
            matches = [
                folder
                for folder in folders
                if folder.get("displayName") == segment
                and (
                    (parent_id is None and not folder.get("parentFolderId"))
                    or (parent_id is not None and folder.get("parentFolderId") == parent_id)
                )
            ]
            if len(matches) > 1:
                raise FabricRestError(f"Multiple workspace folders matched {segment!r}.")
            if matches:
                parent_id = str(matches[0]["id"])
                continue
            create_body: dict[str, Any] = {"displayName": segment}
            if parent_id is not None:
                create_body["parentFolderId"] = parent_id
            created = self.request(
                "POST", f"{FABRIC_API}/workspaces/{workspace_id}/folders", body=create_body
            )
            parent_id = str(created["id"])
            folders.append(created)
        return parent_id

    def move_item_to_folder(
        self,
        workspace_id: str,
        item_id: str,
        current_folder_id: str | None,
        target_folder_id: str | None,
    ) -> None:
        """Move an item into ``target_folder_id`` when it is not already there."""
        if not target_folder_id or current_folder_id == target_folder_id:
            return
        self.request(
            "POST",
            f"{FABRIC_API}/workspaces/{workspace_id}/items/{item_id}/move",
            body={"targetFolderId": target_folder_id},
        )

    def _resolve_created(
        self,
        created: Any,
        workspace_id: str,
        collection: str,
        display_name: str,
        skill_name: str | None,
    ) -> dict[str, Any]:
        if isinstance(created, dict) and created.get("id"):
            return {"id": str(created["id"]), "displayName": created.get("displayName")}
        matches = self._find_by_name(workspace_id, collection, display_name, skill_name)
        if len(matches) != 1:
            raise FabricRestError(
                f"Created {collection} item '{display_name}' could not be resolved."
            )
        return {"id": str(matches[0]["id"]), "displayName": matches[0].get("displayName")}

    def resolve_or_create_item(
        self,
        workspace_id: str,
        collection: str,
        display_name: str,
        *,
        description: str = "",
        folder_id: str | None = None,
        skill_name: str | None = None,
    ) -> dict[str, Any]:
        """Reuse the single exact-name item (moving it into ``folder_id``) or create it.

        Returns ``{"id", "displayName", "action"}`` with action ``reused`` or ``created``.
        """
        matches = self._find_by_name(workspace_id, collection, display_name, skill_name)
        if len(matches) > 1:
            raise FabricRestError(
                f"Multiple {collection} items matched exact displayName '{display_name}'."
            )
        if matches:
            existing = matches[0]
            self.move_item_to_folder(
                workspace_id, str(existing["id"]), existing.get("folderId"), folder_id
            )
            return {
                "id": str(existing["id"]),
                "displayName": existing.get("displayName"),
                "action": "reused",
            }
        create_body: dict[str, Any] = {"displayName": display_name}
        if description:
            create_body["description"] = description
        if folder_id:
            create_body["folderId"] = folder_id
        created = self.request(
            "POST",
            f"{FABRIC_API}/workspaces/{workspace_id}/{collection}",
            body=create_body,
            skill_name=skill_name,
        )
        resolved = self._resolve_created(
            created, workspace_id, collection, display_name, skill_name
        )
        return {**resolved, "action": "created"}

    def set_item_definition(
        self,
        workspace_id: str,
        collection: str,
        payload: Mapping[str, Any],
        *,
        display_name: str | None = None,
        folder_id: str | None = None,
        update_metadata: bool | None = None,
        conflict_behavior: str = "Update",
        skill_name: str | None = None,
    ) -> dict[str, Any]:
        """Create an item from a definition envelope or update the existing item.

        ``update_metadata`` defaults to whether the definition contains a ``.platform``
        part. Returns ``{"id", "displayName", "action"}`` with action ``created``,
        ``updated`` or ``skipped``.
        """
        if conflict_behavior not in ("Fail", "Skip", "Update"):
            raise ValueError(f"Unsupported conflict behavior: {conflict_behavior}")
        name = display_name or str(payload.get("displayName") or "")
        definition = payload.get("definition")
        if not name:
            raise FabricRestError(f"The {collection} definition envelope has no displayName.")
        if not isinstance(definition, Mapping) or not definition.get("parts"):
            raise FabricRestError(
                f"The {collection} definition envelope '{name}' has no definition parts."
            )
        matches = self._find_by_name(workspace_id, collection, name, skill_name)
        if len(matches) > 1:
            raise FabricRestError(
                f"Multiple {collection} items matched exact displayName '{name}'."
            )
        if matches:
            item_id = str(matches[0]["id"])
            if conflict_behavior == "Fail":
                raise FabricRestError(
                    f"{collection} item '{name}' already exists and ConflictBehavior is Fail."
                )
            if conflict_behavior == "Skip":
                return {"id": item_id, "displayName": name, "action": "skipped"}
            self.move_item_to_folder(workspace_id, item_id, matches[0].get("folderId"), folder_id)
            if update_metadata is None:
                update_metadata = any(
                    isinstance(part, Mapping) and part.get("path") == ".platform"
                    for part in definition["parts"]
                )
            suffix = "?updateMetadata=true" if update_metadata else ""
            self.request(
                "POST",
                f"{FABRIC_API}/workspaces/{workspace_id}/{collection}/{item_id}/updateDefinition{suffix}",
                body={"definition": definition},
                skill_name=skill_name,
            )
            return {"id": item_id, "displayName": name, "action": "updated"}
        create_payload = dict(payload)
        if folder_id:
            create_payload["folderId"] = folder_id
        created = self.request(
            "POST",
            f"{FABRIC_API}/workspaces/{workspace_id}/{collection}",
            body=create_payload,
            skill_name=skill_name,
        )
        resolved = self._resolve_created(created, workspace_id, collection, name, skill_name)
        return {**resolved, "action": "created"}

    def upload_multipart_file(
        self,
        url: str,
        file_path: Path,
        *,
        field_name: str = "file",
        skill_name: str | None = None,
    ) -> Any:
        """POST one file as multipart/form-data."""
        boundary = f"----FabricBoundary{uuid.uuid4().hex}"
        file_name = file_path.name.replace('"', "")
        prefix = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{file_name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        data = prefix + file_path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        return self.request(
            "POST",
            url,
            raw_bytes=data,
            content_type=f"multipart/form-data; boundary={boundary}",
            skill_name=skill_name,
        )
