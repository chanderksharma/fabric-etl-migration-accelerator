"""Unit tests for the stdlib Fabric REST client in ``scripts/fabric_rest.py``.

Status-code, Retry-After and long-running-operation behaviour shared with
``FabricApi.psm1`` is covered by the language-neutral vectors in
``tests/test_fabric_rest_vectors.py``; these tests cover the Python-only surface: the urllib
transport, request-host allowlisting, token handling, pagination and resource helpers.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).parents[1]
WS = "11111111-1111-4111-8111-111111111111"
ITEM = "22222222-2222-4222-8222-222222222222"
FOLDER = "33333333-3333-4333-8333-333333333333"
API = f"https://api.fabric.microsoft.com/v1/workspaces/{WS}"
TOKEN = "unit-test-bearer-token"


def _load_client() -> ModuleType:
    path = ROOT / "scripts" / "fabric_rest.py"
    spec = importlib.util.spec_from_file_location("fabric_rest_unit_client", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fabric_rest = _load_client()

# A route returns (status, json_body) or (status, json_body, headers), or None when unexpected.
Route = Callable[[str, str, Any], Any]


class FakeTransport:
    """Routes requests to a callable and records them."""

    def __init__(self, route: Route) -> None:
        self.route = route
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float
    ) -> Any:
        body = (
            json.loads(data) if data and headers.get("Content-Type") == "application/json" else data
        )
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
            }
        )
        routed = self.route(method, url, body)
        if routed is None:
            raise AssertionError(f"Unexpected Fabric request: {method} {url}")
        status, payload, *rest = routed
        response_headers = rest[0] if rest else {}
        raw = b"" if payload is None else json.dumps(payload).encode("utf-8")
        return fabric_rest.HttpResponse(status, response_headers, raw)

    def of(self, method: str) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["method"] == method]


def _client(route: Route, **options: Any) -> tuple[Any, FakeTransport]:
    transport = FakeTransport(route)
    client = fabric_rest.FabricClient(
        options.pop("token", TOKEN),
        skill_name="unit-skill",
        transport=transport,
        sleep=lambda _seconds: None,
        **options,
    )
    return client, transport


@pytest.fixture(autouse=True)
def _no_telemetry_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FABRIC_SKILL_TELEMETRY_OVERRIDE", raising=False)


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/stolen")
            self.end_headers()
            return
        if self.path == "/stolen":
            self.server.stolen = True  # type: ignore[attr-defined]
        self.send_response(500)
        self.send_header("Retry-After", "3")
        self.end_headers()
        self.wfile.write(b'{"errorCode":"Boom"}')

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def local_server() -> Iterator[ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.stolen = False  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def test_urllib_transport_returns_errors_and_never_follows_redirects(
    local_server: ThreadingHTTPServer,
) -> None:
    base = f"http://127.0.0.1:{local_server.server_address[1]}"
    redirected = fabric_rest.urllib_transport("POST", f"{base}/redirect", {}, b"{}", 5)
    assert redirected.status == 302
    assert fabric_rest.header_value(redirected.headers, "location") == "/stolen"
    assert local_server.stolen is False  # type: ignore[attr-defined]

    failed = fabric_rest.urllib_transport("POST", f"{base}/error", {}, b"{}", 5)
    assert failed.status == 500
    assert failed.body == b'{"errorCode":"Boom"}'
    assert fabric_rest.header_value(failed.headers, "RETRY-AFTER") == "3"


@pytest.mark.parametrize(
    "url",
    [
        "http://api.fabric.microsoft.com/v1/workspaces",
        "https://evil.example/v1/workspaces",
        "https://api.fabric.microsoft.com.evil.example/v1/workspaces",
        "https://user@api.fabric.microsoft.com/v1/workspaces",
        "https://api.fabric.microsoft.com:8443/v1/workspaces",
    ],
)
def test_token_is_only_sent_to_fabric_and_power_bi_hosts(url: str) -> None:
    client, transport = _client(lambda *_: (200, {}))
    with pytest.raises(fabric_rest.FabricRestError, match="Refusing to send a Fabric token"):
        client.request("GET", url)
    assert transport.calls == []
    client.request("GET", "https://api.powerbi.com/v1.0/myorg/groups")
    assert len(transport.calls) == 1


def test_request_headers_bodies_and_token_override(monkeypatch: pytest.MonkeyPatch) -> None:
    client, transport = _client(lambda *_: (200, None))
    client.request("POST", f"{API}/items")
    client.request("PATCH", f"{API}/items/x", body={"a": 1})
    client.request("POST", f"{API}/upload", raw_bytes=b"PK", content_type="application/zip")
    monkeypatch.setenv("FABRIC_SKILL_TELEMETRY_OVERRIDE", "override-skill")
    client.request("GET", f"{API}/items", token="other-bearer-token", skill_name="other-skill")

    empty_post, json_patch, raw_post, overridden = transport.calls
    assert empty_post["headers"]["Content-Length"] == "0"
    assert "Content-Type" not in empty_post["headers"]
    assert json_patch["headers"]["Content-Type"] == "application/json"
    assert json_patch["body"] == {"a": 1}
    assert raw_post["headers"]["Content-Type"] == "application/zip"
    assert raw_post["body"] == b"PK"
    assert empty_post["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert empty_post["headers"]["x-ms-fabric-skill"] == "unit-skill"
    assert overridden["headers"]["Authorization"] == "Bearer other-bearer-token"
    assert overridden["headers"]["x-ms-fabric-skill"] == "override-skill"
    assert all(call["timeout"] == 60 for call in transport.calls)


def test_token_provider_is_called_per_request_and_never_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    issued: list[str] = []

    def provider() -> str:
        issued.append(f"{TOKEN}-{len(issued)}")
        return issued[-1]

    responses = iter([(429, None, {"Retry-After": "1"}), (200, {"ok": True})])
    client, transport = _client(lambda *_: next(responses), token=provider)
    caplog.set_level(logging.DEBUG)
    assert client.request("GET", f"{API}/items") == {"ok": True}
    assert issued == [f"{TOKEN}-0"]
    assert transport.calls[1]["headers"]["Authorization"] == f"Bearer {TOKEN}-0"

    client, _ = _client(lambda *_: (401, {"message": f"bad {TOKEN}"}))
    with pytest.raises(fabric_rest.FabricRestError) as error:
        client.request("GET", f"{API}/items")
    assert error.value.status == 401
    assert TOKEN not in str(error.value)
    assert "[REDACTED]" in str(error.value)
    assert caplog.records
    assert not any(TOKEN in record.getMessage() for record in caplog.records)


def test_transport_failures_become_fabric_errors_without_the_token() -> None:
    def broken(*_: Any) -> Any:
        raise TimeoutError("timed out")

    client = fabric_rest.FabricClient(TOKEN, transport=broken, sleep=lambda _s: None)
    with pytest.raises(fabric_rest.FabricRestError, match="timed out") as error:
        client.request("GET", f"{API}/items")
    assert TOKEN not in str(error.value)


def test_max_polls_bounds_long_running_operations() -> None:
    def route(method: str, url: str, _body: Any) -> tuple[int, Any, dict[str, str]]:
        if method == "POST":
            return 202, None, {"Location": "/v1/operations/op-1", "Retry-After": "2"}
        return 200, {"status": "Running"}, {}

    client, transport = _client(route, max_polls=3)
    with pytest.raises(fabric_rest.FabricRestError, match="timed out in status 'Running'"):
        client.request("POST", f"{API}/items", body={})
    assert len(transport.of("GET")) == 3


@pytest.mark.parametrize(
    ("value", "expected"),
    [(" 7 ", 7), ("\u0663", 5), ("-1", 5), ("", 5), (None, 5), ("61", 60)],
)
def test_retry_after_edge_cases(value: str | None, expected: int) -> None:
    assert fabric_rest.retry_after_seconds(value, 0.0) == expected


def test_guid_validation() -> None:
    assert fabric_rest.is_fabric_guid(WS)
    for value in ("", None, "00000000-0000-0000-0000-000000000000", f"{{{WS}}}", f"{WS}\n"):
        assert not fabric_rest.is_fabric_guid(value)
    with pytest.raises(
        fabric_rest.FabricRestError, match="WorkspaceId must be a non-empty GUID: x"
    ):
        fabric_rest.assert_fabric_guid("WorkspaceId", "x")


def test_collection_pagination_is_validated() -> None:
    pages = {
        f"{API}/items": {"value": [{"id": "a"}], "continuationUri": f"{API}/items?token=2"},
        f"{API}/items?token=2": {"value": [{"id": "b"}]},
    }
    client, _ = _client(lambda _m, url, _b: (200, pages.get(url)))
    assert [entry["id"] for entry in client.list_collection(f"{API}/items")] == ["a", "b"]

    for continuation in (
        "https://evil.example/v1/items",
        "http://api.fabric.microsoft.com/v1/workspaces",
        f"{API}/other",
        f"{API}/items",
    ):
        client, transport = _client(
            lambda *_, c=continuation: (200, {"value": [], "continuationUri": c})
        )
        with pytest.raises(fabric_rest.FabricRestError, match="invalid or repeated page URI"):
            client.list_collection(f"{API}/items")
        assert len(transport.calls) == 1

    client, _ = _client(lambda *_: (200, {"value": "oops"}))
    with pytest.raises(fabric_rest.FabricRestError, match="invalid stage-items collection"):
        client.list_collection(f"{API}/items", resource_label="stage-items")
    client, _ = _client(lambda *_: (200, {"value": [{"id": "a"}]}))
    with pytest.raises(fabric_rest.FabricRestError, match="collection entry without a display"):
        client.list_collection(f"{API}/items", require_display_name=True)


def test_resolve_or_create_folder_creates_missing_nested_segments() -> None:
    def route(method: str, url: str, body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 200, {"value": [{"id": "root", "displayName": "FEMA"}]}
        return 201, {"id": f"id-{body['displayName']}", "displayName": body["displayName"]}

    client, transport = _client(route)
    assert client.resolve_or_create_folder(WS, "FEMA/Reports") == "id-Reports"
    assert transport.of("POST")[0]["body"] == {"displayName": "Reports", "parentFolderId": "root"}
    assert client.resolve_or_create_folder(WS, " / ") is None


def test_resolve_or_create_item_reuses_and_moves_or_creates() -> None:
    def existing(method: str, url: str, _body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 200, {"value": [{"id": ITEM, "displayName": "Lake", "folderId": None}]}
        return 200, None

    client, transport = _client(existing)
    reused = client.resolve_or_create_item(WS, "lakehouses", "Lake", folder_id=FOLDER)
    assert reused == {"id": ITEM, "displayName": "Lake", "action": "reused"}
    assert transport.of("POST")[0]["url"] == f"{API}/items/{ITEM}/move"

    listed: list[list[dict[str, str]]] = [[], [{"id": ITEM, "displayName": "Env"}]]

    def created_by_lro(method: str, url: str, _body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 200, {"value": listed.pop(0)}
        return 200, {"status": "Succeeded"}

    client, transport = _client(created_by_lro)
    created = client.resolve_or_create_item(
        WS, "environments", "Env", description="Runtime", folder_id=FOLDER
    )
    assert created["action"] == "created" and created["id"] == ITEM
    assert transport.of("POST")[0]["body"] == {
        "displayName": "Env",
        "description": "Runtime",
        "folderId": FOLDER,
    }


def test_set_item_definition_updates_creates_and_honours_conflicts() -> None:
    payload = {
        "displayName": "Nb",
        "definition": {"parts": [{"path": "notebook-content.ipynb"}, {"path": ".platform"}]},
    }

    def existing(method: str, url: str, _body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 200, {"value": [{"id": ITEM, "displayName": "Nb"}]}
        return 200, None

    client, transport = _client(existing)
    assert client.set_item_definition(WS, "notebooks", payload)["action"] == "updated"
    update = transport.of("POST")[0]
    assert update["url"] == f"{API}/notebooks/{ITEM}/updateDefinition?updateMetadata=true"
    assert update["body"] == {"definition": payload["definition"]}
    assert client.set_item_definition(WS, "notebooks", payload, conflict_behavior="Skip") == {
        "id": ITEM,
        "displayName": "Nb",
        "action": "skipped",
    }
    with pytest.raises(fabric_rest.FabricRestError, match="already exists"):
        client.set_item_definition(WS, "notebooks", payload, conflict_behavior="Fail")

    def missing(method: str, url: str, body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 200, {"value": []}
        return 201, {"id": ITEM, "displayName": body["displayName"]}

    client, transport = _client(missing)
    created = client.set_item_definition(WS, "semanticModels", payload, folder_id=FOLDER)
    assert created["action"] == "created"
    assert transport.of("POST")[0]["body"]["folderId"] == FOLDER
    assert "folderId" not in payload


def test_upload_multipart_file_sends_one_form_part(tmp_path: Path) -> None:
    source = tmp_path / "lib.whl"
    source.write_bytes(b"PK\x03\x04")
    client, transport = _client(lambda *_: (200, None))
    client.upload_multipart_file(f"{API}/environments/e/staging/libraries", source)
    call = transport.calls[0]
    boundary = call["headers"]["Content-Type"].split("boundary=", 1)[1]
    assert call["body"].startswith(f"--{boundary}\r\n".encode())
    assert b'filename="lib.whl"' in call["body"]
    assert call["body"].endswith(f"\r\n--{boundary}--\r\n".encode())
