"""Tests for bounded Microsoft SharePoint intake staging."""

from __future__ import annotations

import io
import json
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import unquote
from urllib.request import Request

import pytest

from accelerator.server import sharepoint
from accelerator.server.sharepoint import SharePointIntakeError, stage_sharepoint_folder
from etl_migration_core.intake.domain import DiscoveryLimits


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.status = 200
        self._body = body
        self._offset = 0

    def read(self, amount: int = -1) -> bytes:
        if amount < 0:
            amount = len(self._body) - self._offset
        chunk = self._body[self._offset : self._offset + amount]
        self._offset += len(chunk)
        return chunk

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        del _args


def _json_response(payload: dict[str, Any]) -> _FakeResponse:
    return _FakeResponse(json.dumps(payload).encode())


@pytest.fixture
def sharepoint_browser_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    class FakePublicClient:
        def get_accounts(self) -> list[dict[str, str]]:
            return []

        def acquire_token_silent(
            self, scopes: list[str], *, account: dict[str, str]
        ) -> None:
            del scopes, account

        def acquire_token_interactive(
            self,
            *,
            scopes: list[str],
            prompt: str,
        ) -> dict[str, str]:
            calls.append(
                {
                    "scopes": scopes,
                    "prompt": prompt,
                }
            )
            return {"access_token": "sharepoint-token"}

    monkeypatch.setenv(
        "SHAREPOINT_CLIENT_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setattr(sharepoint, "_PUBLIC_CLIENTS", {})
    monkeypatch.setattr(
        sharepoint.msal,
        "PublicClientApplication",
        lambda *_args, **_kwargs: FakePublicClient(),
    )
    return calls


def test_stage_sharepoint_folder_downloads_nested_files_with_user_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sharepoint_browser_auth: list[dict[str, object]],
) -> None:
    api_authorizations: list[str | None] = []
    download_authorizations: list[str | None] = []

    def fake_open(request: Request, *, timeout: float) -> _FakeResponse:
        assert timeout in {30, 60}
        url = unquote(request.full_url)
        if "/Files?" in url:
            api_authorizations.append(request.get_header("Authorization"))
            if "/nested" in url:
                return _json_response(
                    {
                        "value": [
                            {
                                "Name": "macro.yxmc",
                                "Length": "5",
                                "ServerRelativeUrl": (
                                    "/sites/migrations/Shared Documents/"
                                    "exports/nested/macro.yxmc"
                                ),
                            }
                        ]
                    }
                )
            return _json_response(
                {
                    "value": [
                        {
                            "Name": "flow.yxmd",
                            "Length": "6",
                            "ServerRelativeUrl": (
                                "/sites/migrations/Shared Documents/"
                                "exports/flow.yxmd"
                            ),
                        }
                    ]
                }
            )
        if "/Folders?" in url:
            api_authorizations.append(request.get_header("Authorization"))
            if "/nested" in url:
                return _json_response({"value": []})
            return _json_response(
                {
                    "value": [
                        {
                            "Name": "nested",
                            "ServerRelativeUrl": (
                                "/sites/migrations/Shared Documents/exports/nested"
                            ),
                        }
                    ]
                }
            )
        if url.endswith("/$value"):
            download_authorizations.append(request.get_header("Authorization"))
            if "flow.yxmd" in url:
                return _FakeResponse(b"<flow>")
            if "macro.yxmc" in url:
                return _FakeResponse(b"macro")
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(sharepoint, "_open", fake_open)
    staged = stage_sharepoint_folder(
        "https://contoso.sharepoint.com/sites/migrations/"
        "Shared%20Documents/exports",
        tmp_path,
    )

    assert [path.relative_to(tmp_path).as_posix() for path in staged] == [
        "flow.yxmd",
        "nested/macro.yxmc",
    ]
    assert (tmp_path / "flow.yxmd").read_bytes() == b"<flow>"
    assert (tmp_path / "nested" / "macro.yxmc").read_bytes() == b"macro"
    assert api_authorizations == ["Bearer sharepoint-token"] * 4
    assert download_authorizations == ["Bearer sharepoint-token"] * 2
    assert sharepoint_browser_auth == [
        {
            "scopes": ["https://contoso.sharepoint.com/AllSites.Read"],
            "prompt": "select_account",
        }
    ]


def test_stage_sharepoint_folder_rejects_untrusted_url_before_authentication(
    tmp_path: Path,
) -> None:
    with pytest.raises(SharePointIntakeError, match="SharePoint tenant"):
        stage_sharepoint_folder("https://example.com/folder", tmp_path, environ={})


def test_stage_sharepoint_folder_rejects_sharing_link_before_authentication(
    tmp_path: Path,
) -> None:
    with pytest.raises(SharePointIntakeError, match="not a Share/Copy-link"):
        stage_sharepoint_folder(
            "https://contoso.sharepoint.com/:f:/g/synthetic?e=private",
            tmp_path,
            environ={},
        )


def test_root_site_address_bar_url_resolves_selected_folder() -> None:
    origin, site_path, folder_path = sharepoint._parse_sharepoint_folder_url(
        "https://contoso.sharepoint.com/Shared%20Documents/Forms/AllItems.aspx"
        "?id=%2FShared%20Documents%2Falteryx-workflows"
        "&viewid=11111111-1111-4111-8111-111111111111"
    )
    assert origin == "https://contoso.sharepoint.com"
    assert site_path == ""
    assert folder_path == "/Shared Documents/alteryx-workflows"


def test_sharepoint_browser_auth_requires_client_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SHAREPOINT_CLIENT_ID", raising=False)
    with pytest.raises(SharePointIntakeError, match="SHAREPOINT_CLIENT_ID"):
        stage_sharepoint_folder(
            "https://contoso.sharepoint.com/sites/migrations/exports",
            tmp_path,
        )


def test_sharepoint_browser_auth_rejects_server_mode(tmp_path: Path) -> None:
    with pytest.raises(SharePointIntakeError, match="only in local or desktop mode"):
        stage_sharepoint_folder(
            "https://contoso.sharepoint.com/sites/migrations/exports",
            tmp_path,
            environ={"ACCELERATOR_MODE": "server"},
        )


def test_sharepoint_browser_auth_reports_cancelled_login(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CancelledPublicClient:
        def get_accounts(self) -> list[dict[str, str]]:
            return []

        def acquire_token_interactive(
            self, **_kwargs: object
        ) -> dict[str, str]:
            return {"error": "access_denied"}

    monkeypatch.setenv(
        "SHAREPOINT_CLIENT_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setattr(sharepoint, "_PUBLIC_CLIENTS", {})
    monkeypatch.setattr(
        sharepoint.msal,
        "PublicClientApplication",
        lambda *_args, **_kwargs: CancelledPublicClient(),
    )
    with pytest.raises(SharePointIntakeError, match="cancelled or did not grant"):
        stage_sharepoint_folder(
            "https://contoso.sharepoint.com/sites/migrations/exports",
            tmp_path,
        )


def test_stage_sharepoint_folder_enforces_declared_file_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sharepoint_browser_auth: list[dict[str, object]],
) -> None:
    del sharepoint_browser_auth

    def fake_open(request: Request, *, timeout: float) -> _FakeResponse:
        del timeout
        url = unquote(request.full_url)
        if "/Files?" in url:
            return _json_response(
                {
                    "value": [
                        {
                            "Name": "large.yxmd",
                            "Length": "11",
                            "ServerRelativeUrl": (
                                "/sites/migrations/Shared Documents/"
                                "exports/large.yxmd"
                            ),
                        }
                    ]
                }
            )
        raise AssertionError("Oversized content must not be downloaded")

    monkeypatch.setattr(sharepoint, "_open", fake_open)
    with pytest.raises(SharePointIntakeError, match="byte file limit"):
        stage_sharepoint_folder(
            "https://contoso.sharepoint.com/sites/migrations/exports",
            tmp_path,
            limits=DiscoveryLimits(max_file_bytes=10),
        )


@pytest.mark.parametrize("failure_stage", ["files", "folders"])
def test_stage_sharepoint_folder_reports_safe_service_error_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
    sharepoint_browser_auth: list[dict[str, object]],
) -> None:
    del sharepoint_browser_auth
    request_id = "11111111-1111-4111-8111-111111111111"
    direct_url = (
        "https://contoso.sharepoint.com/sites/migrations/"
        "Shared%20Documents/exports"
    )
    seen_error: HTTPError | None = None

    def fake_open(request: Request, *, timeout: float) -> _FakeResponse:
        nonlocal seen_error
        del timeout
        if failure_stage == "folders" and "/Files?" in request.full_url:
            return _json_response({"value": []})
        payload = {
            "odata.error": {
                "code": "accessDenied",
                "message": {
                    "value": (
                        f"Access denied for {direct_url}. "
                        "Bearer sharepoint-token; secret=private-secret"
                    )
                },
                "innererror": {"request-id": request_id},
            }
        }
        seen_error = HTTPError(
            request.full_url,
            403,
            "Forbidden",
            Message(),
            io.BytesIO(json.dumps(payload).encode()),
        )
        raise seen_error

    monkeypatch.setattr(sharepoint, "_open", fake_open)
    with pytest.raises(SharePointIntakeError) as caught:
        stage_sharepoint_folder(direct_url, tmp_path)

    message = str(caught.value)
    assert "HTTP 403" in message
    assert "Service code: accessDenied" in message
    assert "Access denied" in message
    assert request_id in message
    expected_stage = (
        "selected folder" if failure_stage == "files" else "nested folders"
    )
    assert expected_stage in message
    for sensitive_value in (
        direct_url,
        "sharepoint-token",
        "private-secret",
    ):
        assert sensitive_value not in message
    assert caught.value.__cause__ is seen_error


@pytest.mark.parametrize("body", [b"<html>Bad request</html>", b"[]", b'{"error": 123}'])
def test_sharepoint_http_error_preserves_status_for_unusable_error_body(
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
) -> None:
    headers = Message()
    headers["request-id"] = "11111111-1111-4111-8111-111111111111"

    def fake_open(request: Request, *, timeout: float) -> _FakeResponse:
        del timeout
        raise HTTPError(
            request.full_url,
            400,
            "Bad Request",
            headers,
            io.BytesIO(body),
        )

    monkeypatch.setattr(sharepoint, "_open", fake_open)
    with pytest.raises(SharePointIntakeError) as caught:
        sharepoint._sharepoint_json(
            "https://contoso.sharepoint.com/sites/migrations/_api/web",
            "token",
            "SharePoint request failed",
        )
    assert "HTTP 400" in str(caught.value)
    assert headers["request-id"] in str(caught.value)
    assert "<html>" not in str(caught.value)


def test_sharepoint_http_error_bounds_detail_response_and_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_read_sizes: list[int | None] = []
    message = "Access denied. " + "x" * sharepoint._HTTP_ERROR_MESSAGE_LIMIT
    payload = json.dumps(
        {"odata.error": {"code": "accessDenied", "message": {"value": message}}}
    ).encode()

    class ErrorBody(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            seen_read_sizes.append(size)
            return super().read(size)

    def fake_open(request: Request, *, timeout: float) -> _FakeResponse:
        del timeout
        raise HTTPError(
            request.full_url,
            403,
            "Forbidden",
            Message(),
            ErrorBody(payload),
        )

    monkeypatch.setattr(sharepoint, "_open", fake_open)
    with pytest.raises(SharePointIntakeError) as caught:
        sharepoint._sharepoint_json(
            "https://contoso.sharepoint.com/sites/migrations/_api/web",
            "token",
            "SharePoint request failed",
        )
    detail = str(caught.value).split("Service code: accessDenied. ", 1)[1]
    assert len(detail) == sharepoint._HTTP_ERROR_MESSAGE_LIMIT
    assert seen_read_sizes == [sharepoint._HTTP_ERROR_BODY_LIMIT + 1]

    oversized = b"x" * (sharepoint._HTTP_ERROR_BODY_LIMIT + 1)

    def oversized_open(request: Request, *, timeout: float) -> _FakeResponse:
        del timeout
        raise HTTPError(
            request.full_url,
            403,
            "Forbidden",
            Message(),
            io.BytesIO(oversized),
        )

    monkeypatch.setattr(sharepoint, "_open", oversized_open)
    with pytest.raises(
        SharePointIntakeError,
        match="Error details exceeded the size limit",
    ):
        sharepoint._sharepoint_json(
            "https://contoso.sharepoint.com/sites/migrations/_api/web",
            "token",
            "SharePoint request failed",
        )
