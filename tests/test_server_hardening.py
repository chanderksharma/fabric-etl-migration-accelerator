"""Regression tests for server hardening: CSRF, CSP, error disclosure, and retries."""

import io
import re
import time
from collections.abc import Iterator
from email.message import Message
from pathlib import Path
from typing import Any, Self
from urllib.error import HTTPError, URLError

import pytest
from fastapi.testclient import TestClient

import accelerator.server.api as api_module
import accelerator.server.routes.deploy as deploy_routes
import accelerator.ui.routes.deployment as ui_deployment_routes
from accelerator.delivery import base as delivery_base
from accelerator.delivery.base import DeploymentDispatchError, http_json_request
from accelerator.runtime.models import RunStatus
from accelerator.server.api import CONTENT_SECURITY_POLICY, app
from accelerator.server.csrf import (
    TOKEN_TTL_SECONDS,
    issue_session_token,
    session_token_expiry,
)
from accelerator.server.schemas import DevSelection

TEMPLATES = Path(api_module.__file__).parents[1] / "ui" / "templates"
INLINE_HANDLER = re.compile(r"\son[a-z]+\s*=|hx-on[:-]", re.IGNORECASE)


class _FeatureFlags:
    def is_enabled(self, _key: str) -> bool:
        return True


class _FakeRunService:
    """Minimal stand-in so route-level guards can be exercised without a run store."""

    closed = False

    def feature_flags(self) -> _FeatureFlags:
        return _FeatureFlags()

    def get_run(self, identity: str, *, include_result: bool = True) -> Any:
        raise KeyError(identity)

    def get_run_status(self, identity: str) -> RunStatus:
        raise KeyError(identity)

    def cancel(self, identity: str) -> Any:
        raise KeyError(identity)


@pytest.fixture
def fake_service() -> Iterator[Any]:
    previous = getattr(app.state, "run_service", None)
    service = _FakeRunService()
    app.state.run_service = service
    try:
        yield service
    finally:
        if previous is None:
            del app.state.run_service
        else:
            app.state.run_service = previous


def _client(**headers: str) -> TestClient:
    return TestClient(app, base_url="http://localhost", headers=headers or None)


def _csrf() -> dict[str, str]:
    return {"x-accelerator-token": app.state.csrf_token}


def test_responses_carry_strict_security_headers() -> None:
    response = _client().get("/health")

    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert "script-src 'self';" in CONTENT_SECURITY_POLICY
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"


def test_served_ui_has_no_inline_script_blocked_by_csp() -> None:
    offenders = [
        f"{path.name}:{number}"
        for path in TEMPLATES.rglob("*.html")
        if path.name != "offline_portfolio_dashboard.html"
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if INLINE_HANDLER.search(line) or re.search(r"<script(?![^>]*\bsrc=)", line)
    ]
    assert offenders == []
    graph_source = (TEMPLATES.parent / "graph_svg.py").read_text(encoding="utf-8")
    assert not INLINE_HANDLER.search(graph_source)


def test_mutations_without_origin_require_the_session_token(
    fake_service: Any,
) -> None:
    rejected = _client().post("/api/runs", json={"snapshot_id": "a" * 64})
    assert rejected.status_code == 403
    assert rejected.text == "Browser session token is required"
    assert _client().post("/ui/runs/missing/cancel").status_code == 403

    def missing(snapshot: str) -> Any:
        raise KeyError(snapshot)

    fake_service.create_run = missing
    accepted = _client(**_csrf()).post("/api/runs", json={"snapshot_id": "a" * 64})
    assert accepted.status_code == 404


def test_desktop_header_clients_skip_session_token_but_cookies_do_not(
    monkeypatch: pytest.MonkeyPatch, fake_service: Any
) -> None:
    monkeypatch.setenv("ACCELERATOR_DESKTOP_TOKEN", "desktop-test-token")

    header_client = _client(**{"x-accelerator-desktop-token": "desktop-test-token"})
    assert header_client.post("/ui/runs/missing/cancel").status_code == 404
    assert (
        header_client.post(
            "/ui/runs/missing/cancel", headers={"origin": "http://localhost"}
        ).status_code
        == 403
    )

    cookie_client = _client(cookie=f"{api_module.DESKTOP_TOKEN_COOKIE}=desktop-test-token")
    assert cookie_client.post("/ui/runs/missing/cancel").status_code == 403
    assert (
        cookie_client.post("/ui/runs/missing/cancel", headers=_csrf()).status_code == 404
    )


def test_server_bearer_clients_skip_session_token(
    monkeypatch: pytest.MonkeyPatch, fake_service: Any
) -> None:
    monkeypatch.setenv("ACCELERATOR_MODE", "server")
    monkeypatch.setenv("ACCELERATOR_API_TOKEN", "bearer-test-token")
    client = _client(authorization="Bearer bearer-test-token")

    assert client.post("/ui/runs/missing/cancel").status_code == 404
    assert (
        client.post(
            "/ui/runs/missing/cancel", headers={"origin": "http://localhost"}
        ).status_code
        == 403
    )


def test_readiness_hides_internal_errors_behind_request_id(
    fake_service: Any, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_connection() -> Any:
        raise OSError("disk failure at C:\\secret\\runs.db")

    fake_service._connection = broken_connection
    with caplog.at_level("ERROR", logger="accelerator.server.api"):
        response = _client().get("/readyz", headers={"x-request-id": "req-ready-1"})

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "secret" not in detail
    assert "req-ready-1" in detail
    assert "secret" in caplog.text


def test_api_os_errors_are_not_disclosed_but_validation_errors_are(
    fake_service: Any,
) -> None:
    def fail(_snapshot: str) -> Any:
        raise PermissionError("Access denied: C:\\Users\\secret\\state.db")

    fake_service.create_run = fail
    response = _client(**_csrf()).post(
        "/api/runs", json={"snapshot_id": "a" * 64}, headers={"x-request-id": "req-os-1"}
    )
    assert response.status_code == 409
    assert "secret" not in response.json()["detail"]
    assert "req-os-1" in response.json()["detail"]

    def reject(_snapshot: str) -> Any:
        raise ValueError("Snapshot has no workflows")

    fake_service.create_run = reject
    response = _client(**_csrf()).post("/api/runs", json={"snapshot_id": "a" * 64})
    assert response.json()["detail"] == "Snapshot has no workflows"


@pytest.mark.parametrize("count", ["abc", "-1", "10001", "9" * 5000])
def test_start_run_rejects_unbounded_assignment_counts(
    fake_service: Any, count: str
) -> None:
    def unexpected(*_args: object) -> Any:
        raise AssertionError("create_run must not be reached")

    fake_service.create_run = unexpected
    response = _client(**_csrf()).post(
        "/ui/runs/start", data={"snapshot_id": "snap", "assignment_count": count}
    )
    assert response.status_code == 400


def test_unknown_run_progress_and_cancel_return_404(fake_service: Any) -> None:
    client = _client(**_csrf())
    assert client.get("/ui/runs/missing/progress").status_code == 404
    assert client.post("/ui/runs/missing/cancel").status_code == 404


def test_progress_polling_does_not_load_full_results(fake_service: Any) -> None:
    def full_run(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("progress polling must not deserialize full results")

    fake_service.get_run = full_run
    fake_service.get_run_status = lambda identity: RunStatus(
        id=identity, snapshot_id="snap", status="running", processed=1, total=4, cache_hits=0
    )
    response = _client().get("/ui/runs/run-123/progress")
    assert response.status_code == 200
    assert "Processed 1 of 4 workflow(s)" in response.text
    assert 'hx-get="/ui/runs/run-123/progress"' in response.text


def test_dry_runs_use_the_configured_settings_workspace(
    monkeypatch: pytest.MonkeyPatch, fake_service: Any
) -> None:
    monkeypatch.setenv("FABRIC_WORKSPACE_ID", "fabric-ws")
    monkeypatch.setenv("ACCELERATOR_DEV_WORKSPACE", "legacy-ws")
    approved: list[str | None] = []

    def capture(_candidates: object, **kwargs: Any) -> Any:
        approved.append(kwargs["approved_workspace"])
        raise ValueError("captured")

    monkeypatch.setattr(deploy_routes, "dry_run", capture)
    monkeypatch.setattr(ui_deployment_routes, "dry_run", capture)
    monkeypatch.setattr(deploy_routes, "preview_run", lambda *_args: [])
    with pytest.raises(ValueError, match="captured"):
        deploy_routes.deployment_preview("run-1", DevSelection(workspace="fabric-ws"))

    fake_service.supports_generation = lambda _identity: True
    fake_service.preview_candidates = lambda _identity, _target: []
    response = _client(**_csrf()).post("/ui/deployment/dry-run", data={"run_id": "run-1"})
    assert response.status_code == 200
    assert approved == ["fabric-ws", "fabric-ws"]


class _Response:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.payload


def _http_error(code: int, body: bytes = b"", retry_after: str | None = None) -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError("https://api.example/x", code, "error", headers, io.BytesIO(body))


def _scripted_urlopen(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[BaseException | bytes]
) -> list[str]:
    calls: list[str] = []

    def fake_urlopen(request: Any, timeout: float) -> _Response:
        calls.append(request.get_method())
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return _Response(outcome)

    monkeypatch.setattr(delivery_base, "urlopen", fake_urlopen)
    return calls


def _request(method: str = "GET", **kwargs: Any) -> dict[str, Any] | None:
    return http_json_request(
        provider_label="GitHub",
        api_base="https://api.example",
        method=method,
        path="/repos/owner/repo",
        headers={"Authorization": "Bearer secret-token-value"},
        **kwargs,
    )


def test_provider_requests_retry_transient_failures_with_capped_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _scripted_urlopen(
        monkeypatch,
        [_http_error(429, retry_after="120"), URLError(TimeoutError()), b'{"ok": true}'],
    )
    delays: list[float] = []

    assert _request(sleep=delays.append) == {"ok": True}
    assert calls == ["GET", "GET", "GET"]
    assert delays[0] == 30.0
    assert 1.0 <= delays[1] <= 1.5


def test_provider_requests_stop_after_three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _scripted_urlopen(monkeypatch, [_http_error(503) for _ in range(3)])
    delays: list[float] = []

    with pytest.raises(DeploymentDispatchError, match=r"\(503\)"):
        _request(sleep=delays.append)
    assert len(calls) == 3
    assert len(delays) == 2


def test_ambiguous_dispatch_failures_are_not_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _scripted_urlopen(monkeypatch, [_http_error(502)])

    with pytest.raises(DeploymentDispatchError, match=r"\(502\)"):
        _request("POST", body={}, sleep=lambda _delay: None)
    assert calls == ["POST"]


def test_provider_error_bodies_are_truncated_and_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b"echo secret-token-value " + b"x" * 500
    _scripted_urlopen(monkeypatch, [_http_error(422, body)])

    with pytest.raises(DeploymentDispatchError) as raised:
        _request()
    message = str(raised.value)
    assert "secret-token-value" not in message
    assert "[REDACTED]" in message
    excerpt = message.split("(422): ", 1)[1]
    assert len(excerpt) <= 203


def test_signed_session_tokens_work_on_every_replica_until_they_expire(
    monkeypatch: pytest.MonkeyPatch, fake_service: Any, request: pytest.FixtureRequest
) -> None:
    secret = "replica-shared-secret-of-32-bytes!"
    other_replica = issue_session_token(secret)
    process_token = app.state.csrf_token
    request.addfinalizer(lambda: setattr(app.state, "csrf_token", process_token))

    def missing(snapshot: str) -> Any:
        raise KeyError(snapshot)

    fake_service.create_run = missing

    def post(token: str) -> int:
        return (
            _client(**{"x-accelerator-token": token})
            .post("/api/runs", json={"snapshot_id": "a" * 64})
            .status_code
        )

    assert post(other_replica) == 403
    monkeypatch.setenv("ACCELERATOR_SESSION_SECRET", secret)
    assert post(other_replica) == 404
    issued = _client().get("/api/session").json()["token"]
    assert session_token_expiry(issued, secret) is not None
    assert post(issued) == 404

    tampered = other_replica[:-2] + ("A" if other_replica[-2] != "A" else "B") + other_replica[-1]
    expired = issue_session_token(secret, now=time.time() - 2 * TOKEN_TTL_SECONDS)
    forged = issue_session_token("a-different-secret-of-32-bytes!!!")
    assert [post(token) for token in (tampered, expired, forged, "")] == [403, 403, 403, 403]