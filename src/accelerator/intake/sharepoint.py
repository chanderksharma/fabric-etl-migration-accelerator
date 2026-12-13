"""Bounded Microsoft SharePoint folder staging through Microsoft Graph."""

from __future__ import annotations

import json
import os
import re
import threading
from collections import deque
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen

import msal as msal  # type: ignore[import-untyped]

from etl_migration_core.intake.discovery import validate_member_path
from etl_migration_core.intake.domain import DiscoveryLimits
from etl_migration_core.sources.alteryx.graph import redact

_JSON_RESPONSE_LIMIT = 4 * 1024 * 1024
_HTTP_ERROR_BODY_LIMIT = 8192
_HTTP_ERROR_MESSAGE_LIMIT = 512
_DOWNLOAD_CHUNK_BYTES = 1024 * 1024
_AUTH_LOCK = threading.Lock()
_PUBLIC_CLIENTS: dict[str, msal.PublicClientApplication] = {}


class SharePointIntakeError(ValueError):
    """Report a safe, actionable SharePoint intake failure."""


class _HttpResponse(Protocol):
    status: int

    def read(self, amount: int = -1) -> bytes: ...

    def __enter__(self) -> _HttpResponse: ...

    def __exit__(self, *args: object) -> None: ...


def stage_sharepoint_folder(
    folder_url: str,
    sandbox: Path,
    *,
    environ: Mapping[str, str] | None = None,
    limits: DiscoveryLimits | None = None,
) -> list[Path]:
    """Download a SharePoint folder tree into a bounded private sandbox."""
    normalized_url = _validate_sharepoint_url(folder_url)
    site_origin, site_path, root_folder = _parse_sharepoint_folder_url(normalized_url)
    token = _acquire_sharepoint_token(site_origin, environ)
    bounds = limits or DiscoveryLimits()

    sandbox.mkdir(parents=True, exist_ok=True)
    queue: deque[tuple[str, PurePosixPath]] = deque(
        [(root_folder, PurePosixPath())]
    )
    staged: list[Path] = []
    seen_paths: set[str] = set()
    entry_count = 0
    total_size = 0

    while queue:
        server_relative_folder, relative_folder = queue.popleft()
        folder_argument = _odata_path_argument(server_relative_folder)
        files_url: str | None = (
            f"{site_origin}{site_path}/_api/web/"
            f"GetFolderByServerRelativePath(decodedurl='{folder_argument}')/Files"
            "?$select=Name,Length,ServerRelativeUrl"
        )
        while files_url:
            page = _sharepoint_json(
                _validate_sharepoint_api_url(files_url, site_origin, site_path),
                token,
                "SharePoint could not read the selected folder",
            )
            items = page.get("value")
            if not isinstance(items, list):
                raise SharePointIntakeError(
                    "SharePoint returned an invalid file listing."
                )
            for raw_item in items:
                if not isinstance(raw_item, dict):
                    raise SharePointIntakeError(
                        "SharePoint returned an invalid file item."
                    )
                name = _required_text(
                    raw_item,
                    "Name",
                    "SharePoint returned a file without a name.",
                )
                relative_path = validate_member_path(
                    Path("sharepoint"), str(relative_folder / name)
                )
                key = str(relative_path).casefold()
                if key in seen_paths:
                    raise SharePointIntakeError(
                        f"SharePoint folder contains colliding path: {relative_path}"
                    )
                seen_paths.add(key)
                entry_count += 1
                if entry_count > bounds.max_archive_entries:
                    raise SharePointIntakeError(
                        f"SharePoint folder exceeds the {bounds.max_archive_entries} entry limit."
                    )

                declared_value = raw_item.get("Length")
                try:
                    declared_size = int(str(declared_value))
                except (TypeError, ValueError) as error:
                    raise SharePointIntakeError(
                        f"SharePoint returned an invalid size for {relative_path}."
                    ) from error
                if declared_size < 0:
                    raise SharePointIntakeError(
                        f"SharePoint returned an invalid size for {relative_path}."
                    )
                if declared_size > bounds.max_file_bytes:
                    raise SharePointIntakeError(
                        f"{relative_path} exceeds the {bounds.max_file_bytes} byte file limit."
                    )
                if total_size + declared_size > bounds.max_archive_uncompressed_bytes:
                    raise SharePointIntakeError(
                        "SharePoint folder exceeds the aggregate intake size limit."
                    )
                server_relative_file = _required_text(
                    raw_item,
                    "ServerRelativeUrl",
                    f"SharePoint did not provide a file path for {relative_path}.",
                )
                download_url = (
                    f"{site_origin}{site_path}/_api/web/"
                    "GetFileByServerRelativePath"
                    f"(decodedurl='{_odata_path_argument(server_relative_file)}')/$value"
                )
                destination = sandbox.joinpath(*relative_path.parts)
                actual_size = _download_file(
                    download_url,
                    destination,
                    file_limit=bounds.max_file_bytes,
                    remaining_limit=bounds.max_archive_uncompressed_bytes - total_size,
                    token=token,
                )
                total_size += actual_size
                staged.append(destination)

            next_value = page.get("@odata.nextLink")
            if next_value is not None and not isinstance(next_value, str):
                raise SharePointIntakeError(
                    "SharePoint returned an invalid paging link."
                )
            files_url = next_value

        folders_url: str | None = (
            f"{site_origin}{site_path}/_api/web/"
            f"GetFolderByServerRelativePath(decodedurl='{folder_argument}')/Folders"
            "?$select=Name,ServerRelativeUrl"
        )
        while folders_url:
            page = _sharepoint_json(
                _validate_sharepoint_api_url(
                    folders_url, site_origin, site_path
                ),
                token,
                "SharePoint could not read nested folders",
            )
            items = page.get("value")
            if not isinstance(items, list):
                raise SharePointIntakeError(
                    "SharePoint returned an invalid folder listing."
                )
            for raw_item in items:
                if not isinstance(raw_item, dict):
                    raise SharePointIntakeError(
                        "SharePoint returned an invalid folder item."
                    )
                name = _required_text(
                    raw_item,
                    "Name",
                    "SharePoint returned a folder without a name.",
                )
                relative_path = validate_member_path(
                    Path("sharepoint"), str(relative_folder / name)
                )
                key = str(relative_path).casefold()
                if key in seen_paths:
                    raise SharePointIntakeError(
                        f"SharePoint folder contains colliding path: {relative_path}"
                    )
                seen_paths.add(key)
                entry_count += 1
                if entry_count > bounds.max_archive_entries:
                    raise SharePointIntakeError(
                        f"SharePoint folder exceeds the {bounds.max_archive_entries} entry limit."
                    )
                server_relative_child = _required_text(
                    raw_item,
                    "ServerRelativeUrl",
                    "SharePoint returned a folder without a path.",
                )
                queue.append((server_relative_child, relative_path))
            next_value = page.get("@odata.nextLink")
            if next_value is not None and not isinstance(next_value, str):
                raise SharePointIntakeError(
                    "SharePoint returned an invalid paging link."
                )
            folders_url = next_value

    if not staged:
        raise SharePointIntakeError("The SharePoint folder contains no downloadable files.")
    return staged


def _validate_sharepoint_url(value: str) -> str:
    normalized = value.strip()
    if not normalized or len(normalized) > 2048:
        raise SharePointIntakeError("Enter a valid SharePoint folder URL.")
    parsed = urlparse(normalized)
    hostname = (parsed.hostname or "").casefold()
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or not hostname.endswith(".sharepoint.com")
    ):
        raise SharePointIntakeError("Use an HTTPS URL on your SharePoint tenant.")
    return normalized


def _parse_sharepoint_folder_url(value: str) -> tuple[str, str, str]:
    parsed = urlparse(value)
    requested_path = dict(
        item.split("=", 1)
        for item in parsed.query.split("&")
        if "=" in item
    ).get("id", parsed.path)
    decoded_path = unquote(requested_path).rstrip("/")
    segments = [segment for segment in decoded_path.split("/") if segment]
    site_index = next(
        (
            index
            for index, segment in enumerate(segments)
            if segment.casefold() in {"sites", "teams"}
        ),
        -1,
    )
    if site_index >= 0 and site_index + 1 >= len(segments):
        raise SharePointIntakeError("The SharePoint site URL is incomplete.")
    if site_index < 0 and any(
        segment.casefold().startswith(":") for segment in segments
    ):
        raise SharePointIntakeError(
            "Use a direct SharePoint folder address, not a Share/Copy-link URL."
        )
    site_path = (
        "/" + "/".join(segments[site_index : site_index + 2])
        if site_index >= 0
        else ""
    )
    if decoded_path.casefold() == site_path.casefold():
        raise SharePointIntakeError(
            "Select a document-library folder below the SharePoint site root."
        )
    return f"{parsed.scheme}://{parsed.netloc}", site_path, decoded_path


def _odata_path_argument(value: str) -> str:
    return quote(value.replace("'", "''"), safe="/")


def _validate_sharepoint_api_url(
    value: str, site_origin: str, site_path: str
) -> str:
    parsed = urlparse(value)
    expected = urlparse(site_origin)
    if (
        parsed.scheme != "https"
        or parsed.netloc.casefold() != expected.netloc.casefold()
        or not parsed.path.casefold().startswith(
            f"{site_path}/_api/".casefold()
        )
    ):
        raise SharePointIntakeError(
            "SharePoint returned an untrusted paging link."
        )
    return value


def _acquire_sharepoint_token(
    site_origin: str, environ: Mapping[str, str] | None = None
) -> str:
    process_environment = dict(os.environ)
    if environ is not None:
        process_environment.update(environ)
    mode = (process_environment.get("ACCELERATOR_MODE") or "local").strip().casefold()
    if mode == "server":
        raise SharePointIntakeError(
            "SharePoint browser sign-in is available only in local or desktop mode."
        )
    client_id = (process_environment.get("SHAREPOINT_CLIENT_ID") or "").strip()
    if not client_id:
        raise SharePointIntakeError(
            "SharePoint browser sign-in requires SHAREPOINT_CLIENT_ID configuration."
        )

    with _AUTH_LOCK:
        client = _PUBLIC_CLIENTS.get(client_id)
        if client is None:
            client = msal.PublicClientApplication(
                client_id,
                authority="https://login.microsoftonline.com/organizations",
            )
            _PUBLIC_CLIENTS[client_id] = client
        scopes = [f"{site_origin}/AllSites.Read"]
        accounts = client.get_accounts()
        result = (
            client.acquire_token_silent(scopes, account=accounts[0])
            if accounts
            else None
        )
        if result is None:
            result = client.acquire_token_interactive(
                scopes=scopes,
                prompt="select_account",
            )
        token = result.get("access_token") if isinstance(result, dict) else None
        if not isinstance(token, str) or not token:
            raise SharePointIntakeError(
                "SharePoint browser sign-in was cancelled or did not grant read access."
            )
        return token


def _sharepoint_json(
    url: str, token: str, context: str
) -> dict[str, Any]:
    request = Request(
        url,
        headers={
            "Accept": "application/json;odata=nometadata",
            "Authorization": f"Bearer {token}",
        },
    )
    return _request_json(request, context)


def _http_error_details(error: HTTPError, request: Request) -> str:
    details: list[str] = []
    request_id = error.headers.get("request-id") if error.headers else None
    try:
        content = error.read(_HTTP_ERROR_BODY_LIMIT + 1)
    except (OSError, URLError):
        details.append("Error details could not be read.")
        content = b""
    finally:
        error.close()

    payload: object = None
    if len(content) > _HTTP_ERROR_BODY_LIMIT:
        details.append("Error details exceeded the size limit.")
    elif content:
        try:
            payload = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError):
            details.append("Error details were not valid JSON.")
    error_info = (
        payload.get("error", payload.get("odata.error"))
        if isinstance(payload, dict)
        else None
    )
    if isinstance(error_info, dict):
        code = error_info.get("code")
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", code):
            details.append(f"Service code: {code}.")
        message = error_info.get("message")
        if isinstance(message, dict):
            message = message.get("value")
        if isinstance(message, str) and message.strip():
            message = re.sub(
                r"https?://[^\s\"'<>]+", "[redacted URL]", message, flags=re.IGNORECASE
            )
            message = re.sub(r"u![A-Za-z0-9_-]+", "[redacted sharing token]", message)
            authorization = request.get_header("Authorization")
            if isinstance(authorization, str) and authorization.startswith("Bearer "):
                token = authorization.removeprefix("Bearer ")
                if token:
                    message = message.replace(token, "[redacted]")
            message = redact(message)
            message = " ".join(message.split())
            details.append(message[:_HTTP_ERROR_MESSAGE_LIMIT])
        inner_error = error_info.get("innerError", error_info.get("innererror"))
        if not request_id and isinstance(inner_error, dict):
            request_id = inner_error.get("request-id")
    elif content and not details:
        details.append("No structured error details were returned.")
    if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9-]{1,100}", request_id):
        details.append(f"Request ID: {request_id}.")
    return " ".join(details)


def _request_json(request: Request, context: str) -> dict[str, Any]:
    try:
        with _open(request, timeout=30) as response:
            content = response.read(_JSON_RESPONSE_LIMIT + 1)
    except HTTPError as error:
        detail = _http_error_details(error, request)
        raise SharePointIntakeError(f"{context}: HTTP {error.code}. {detail}".rstrip()) from error
    except TimeoutError as error:
        raise SharePointIntakeError(f"{context}: request timed out.") from error
    except URLError as error:
        raise SharePointIntakeError(f"{context}: {error.reason}.") from error
    if len(content) > _JSON_RESPONSE_LIMIT:
        raise SharePointIntakeError(f"{context}: response exceeded the size limit.")
    try:
        payload = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SharePointIntakeError(f"{context}: invalid JSON response.") from error
    if not isinstance(payload, dict):
        raise SharePointIntakeError(f"{context}: invalid response shape.")
    return cast(dict[str, Any], payload)


def _download_file(
    download_url: str,
    destination: Path,
    *,
    file_limit: int,
    remaining_limit: int,
    token: str,
) -> int:
    parsed = urlparse(download_url)
    hostname = (parsed.hostname or "").casefold()
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or not hostname.endswith(".sharepoint.com")
    ):
        raise SharePointIntakeError("Microsoft Graph returned an untrusted download URL.")

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.partial")
    size = 0
    try:
        request = Request(
            download_url,
            headers={
                "Accept": "application/octet-stream",
                "Authorization": f"Bearer {token}",
            },
        )
        with _open(request, timeout=60) as response, temporary.open("wb") as target:
            while chunk := response.read(_DOWNLOAD_CHUNK_BYTES):
                size += len(chunk)
                if size > file_limit or size > remaining_limit:
                    raise SharePointIntakeError(
                        f"{destination.name} exceeds the SharePoint intake size limit."
                    )
                target.write(chunk)
        temporary.replace(destination)
    except HTTPError as error:
        raise SharePointIntakeError(
            f"Microsoft Graph could not download {destination.name}: HTTP {error.code}."
        ) from error
    except TimeoutError as error:
        raise SharePointIntakeError(
            f"Microsoft Graph could not download {destination.name}: request timed out."
        ) from error
    except URLError as error:
        raise SharePointIntakeError(
            f"Microsoft Graph could not download {destination.name}: {error.reason}."
        ) from error
    finally:
        temporary.unlink(missing_ok=True)
    return size


def _required_text(item: dict[str, Any], key: str, message: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value:
        raise SharePointIntakeError(message)
    return value


def _open(request: Request, *, timeout: float) -> _HttpResponse:
    return cast(_HttpResponse, urlopen(request, timeout=timeout))


__all__ = [
    "SharePointIntakeError",
    "stage_sharepoint_folder",
]
