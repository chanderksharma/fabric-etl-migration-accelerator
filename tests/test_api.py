"""API contract tests."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from accelerator.server.api import app


def _csrf_client() -> TestClient:
    """Client that presents the per-process session token required for mutations."""
    return TestClient(
        app,
        base_url="http://localhost",
        headers={"x-accelerator-token": app.state.csrf_token},
    )


def test_health_reports_version() -> None:
    response = TestClient(app, base_url="http://localhost").get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_desktop_session_token_protects_the_embedded_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACCELERATOR_DESKTOP_TOKEN", "desktop-test-token")
    client = TestClient(app, base_url="http://localhost")

    assert client.get("/health").status_code == 401
    assert (
        client.get(
            "/health",
            headers={"x-accelerator-desktop-token": "wrong-token"},
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/health",
            headers={"x-accelerator-desktop-token": "desktop-test-token"},
        ).status_code
        == 200
    )

    bootstrap = client.get(
        "/",
        params={"desktop_token": "desktop-test-token"},
        follow_redirects=False,
    )
    assert bootstrap.status_code == 307
    assert "accelerator-desktop-token=" in bootstrap.headers["set-cookie"]
    assert client.get("/health").status_code == 200


def test_desktop_session_rejects_query_tokens_outside_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACCELERATOR_DESKTOP_TOKEN", "desktop-test-token")

    response = TestClient(app, base_url="http://localhost").get(
        "/health",
        params={"desktop_token": "desktop-test-token"},
    )

    assert response.status_code == 401


def test_preview_returns_shared_discovery_contract(tmp_path: Path) -> None:
    workflow = tmp_path / "sample.yxmd"
    workflow.write_text("<Workflow />", encoding="utf-8")

    response = TestClient(app, base_url="http://localhost").get(
        "/api/intake/preview", params={"path": str(tmp_path)}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["workflow_count"] == 1
    assert body["workflows"][0]["display_path"] == "sample.yxmd"


def test_preview_rejects_missing_path() -> None:
    response = TestClient(app, base_url="http://localhost").get(
        "/api/intake/preview",
        params={"path": "Z:\\a-path-that-does-not-exist"},
    )

    assert response.status_code == 400
    assert response.json()["detail"]["reason"] == "missing_path"


def test_upload_preview_processes_browser_files() -> None:
    response = _csrf_client().post(
        "/api/intake/upload",
        data={"mode": "files"},
        files=[
            ("files", ("sample.yxmd", b"<Workflow />", "application/xml")),
            ("files", ("notes.txt", b"skip", "text/plain")),
        ],
    )

    assert response.status_code == 200
    body = response.json()
    assert body["workflow_count"] == 1
    assert body["skipped_count"] == 1


def test_folder_upload_accepts_more_than_one_thousand_named_files() -> None:
    files = [
        ("files", (f"notes-{index}.txt", b"x", "text/plain"))
        for index in range(1001)
    ]
    response = _csrf_client().post(
        "/api/intake/upload",
        data={"mode": "folder"},
        files=files,
    )

    assert "Too many files" not in response.text
    assert response.status_code == 200


def test_upload_preview_rejects_path_traversal() -> None:
    response = _csrf_client().post(
        "/api/intake/upload",
        data={"mode": "files"},
        files=[("files", ("../escape.yxmd", b"<Workflow />", "application/xml"))],
    )

    assert response.status_code == 400


def test_upload_assessment_returns_deterministic_result() -> None:
    workflow = b"""
    <AlteryxDocument>
      <Nodes>
        <Node ToolID="1"><GuiSettings Plugin="AlteryxBasePluginsGui.Filter.Filter" /></Node>
      </Nodes>
    </AlteryxDocument>
    """
    response = _csrf_client().post(
        "/api/assessment/upload",
        data={"mode": "files"},
        files=[("files", ("sample.yxmd", workflow, "application/xml"))],
    )

    assert response.status_code == 200
    body = response.json()
    assert body["workflow_count"] == 1
    assert body["assessments"][0]["recommended_target"] == "Dataflow Gen2"


def test_browse_local_folder_returns_picked_path_and_handles_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import accelerator.server.routes.intake as intake_routes

    client = _csrf_client()

    monkeypatch.setattr(intake_routes, "_pick_local_folder", lambda: "C:\\workflows")
    picked = client.post("/api/snapshots/browse-folder")
    assert picked.status_code == 200
    assert picked.json() == {"path": "C:\\workflows"}

    monkeypatch.setattr(intake_routes, "_pick_local_folder", lambda: None)
    cancelled = client.post("/api/snapshots/browse-folder")
    assert cancelled.status_code == 200
    assert cancelled.json() == {"path": None}

    def fail_picker() -> str | None:
        raise RuntimeError("Native folder picker is unavailable")

    monkeypatch.setattr(intake_routes, "_pick_local_folder", fail_picker)
    unavailable = client.post("/api/snapshots/browse-folder")
    assert unavailable.status_code == 501


def test_resolve_web_root_supports_wheel_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import accelerator.server.app as api_module

    monkeypatch.delenv("ACCELERATOR_WEB_ROOT", raising=False)
    fake_site_pkg = tmp_path / "venv" / "Lib" / "site-packages" / "accelerator" / "server"
    fake_site_pkg.mkdir(parents=True)
    fake_api = fake_site_pkg / "api.py"
    fake_api.write_text("", encoding="utf-8")
    monkeypatch.setattr(api_module, "__file__", str(fake_api))

    repo_cwd = tmp_path / "workspace"
    cwd_dist = repo_cwd / "apps" / "web" / "dist"
    cwd_dist.mkdir(parents=True)
    (cwd_dist / "index.html").write_text("<div id='root'></div>", encoding="utf-8")
    monkeypatch.chdir(repo_cwd)

    assert api_module.resolve_web_root() == cwd_dist

    packaged = fake_site_pkg.parent / "web_dist"
    packaged.mkdir(parents=True)
    (packaged / "index.html").write_text("<div id='root'></div>", encoding="utf-8")
    assert api_module.resolve_web_root() == packaged


def test_server_mode_requires_bearer_auth_and_blocks_local_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_MODE", "server")
    monkeypatch.delenv("ACCELERATOR_API_TOKEN", raising=False)
    monkeypatch.delenv("ACCELERATOR_ALLOW_LOCAL_FILESYSTEM", raising=False)
    client = TestClient(app, base_url="http://localhost")

    assert client.get("/health").status_code == 200
    assert client.get("/api/targets").status_code == 503

    monkeypatch.setenv("ACCELERATOR_API_TOKEN", "server-secret-token")
    assert client.get("/api/targets").status_code == 401
    assert (
        client.get(
            "/api/targets",
            headers={"Authorization": "Bearer wrong-token"},
        ).status_code
        == 401
    )
    auth = {"Authorization": "Bearer server-secret-token"}
    assert client.get("/api/targets", headers=auth).status_code == 200
    assert (
        client.get("/api/intake/preview", params={"path": str(tmp_path)}, headers=auth).status_code
        == 403
    )
    assert (
        client.post("/api/snapshots/local", json={"path": str(tmp_path)}, headers=auth).status_code
        == 403
    )
    assert client.post("/api/snapshots/browse-folder", headers=auth).status_code == 403


def test_allowed_hosts_setting_controls_host_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert TestClient(app, base_url="http://app.internal.example").get("/health").status_code == 400

    monkeypatch.setenv("ACCELERATOR_ALLOWED_HOSTS", "localhost,*.internal.example")
    assert TestClient(app, base_url="http://app.internal.example").get("/health").status_code == 200
    assert TestClient(app, base_url="http://evil.other.example").get("/health").status_code == 400


def test_request_id_propagation_and_readiness_probes() -> None:
    client = TestClient(app, base_url="http://localhost")

    live = client.get("/livez", headers={"X-Request-ID": "req-abc.123"})
    assert live.status_code == 200
    assert live.headers["x-request-id"] == "req-abc.123"

    generated = client.get("/livez", headers={"X-Request-ID": "bad id with spaces!"})
    assert generated.status_code == 200
    assert generated.headers["x-request-id"] != "bad id with spaces!"
    assert len(generated.headers["x-request-id"]) == 32

    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert ready.json()["failed_plugins"] == 0


def test_json_logging_includes_bound_correlation_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json
    import logging

    from accelerator.settings import Settings, bind_log_context, configure_logging

    configure_logging(Settings(log_level="INFO", log_format="json"))
    try:
        with bind_log_context(request_id="req-789", run_id="run-012"):
            logging.getLogger("accelerator.test").info("structured check")
    finally:
        configure_logging(Settings(log_level="INFO", log_format="text"))

    lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    record = json.loads(lines[-1])
    assert record["message"] == "structured check"
    assert record["request_id"] == "req-789"
    assert record["run_id"] == "run-012"





SCALE_OUT_ENVIRONMENT = {
    "ACCELERATOR_STATE_BACKEND": "postgres",
    "ACCELERATOR_DATABASE_URL": "postgresql://accelerator@db.invalid/accelerator",
    "ACCELERATOR_OBJECT_BACKEND": "azure-blob",
    "ACCELERATOR_BLOB_ACCOUNT_URL": "https://account.blob.core.windows.net",
    "ACCELERATOR_SESSION_SECRET": "s" * 32,
}


class _IdleRunService:
    """Stands in for the shared store so role gating is tested without PostgreSQL."""

    closed = False

    def close(self) -> None:
        self.closed = True


def test_api_role_serves_http_without_running_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in {**SCALE_OUT_ENVIRONMENT, "ACCELERATOR_ROLE": "api"}.items():
        monkeypatch.setenv(name, value)
    service = _IdleRunService()
    monkeypatch.setattr(app.state, "run_service", service, raising=False)

    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/livez").status_code == 200
        assert getattr(app.state, "worker_wakeup", None) is None
        assert getattr(app.state, "worker_loop", None) is None
    assert service.closed


def test_worker_role_refuses_to_serve_http(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {**SCALE_OUT_ENVIRONMENT, "ACCELERATOR_ROLE": "worker"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(app.state, "run_service", _IdleRunService(), raising=False)

    with (
        pytest.raises(RuntimeError, match="tool worker"),
        TestClient(app, base_url="http://localhost"),
    ):
        pass