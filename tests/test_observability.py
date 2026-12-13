"""Correlated structured logs, the audit trail, opt-in metrics, and pricing containment."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from accelerator.delivery.github import (
    GitHubDeploymentResult,
    GitHubDeploymentSelection,
    GitHubDeploymentService,
)
from accelerator.runtime.features import FeatureFlags
from accelerator.runtime.runs import RunService
from accelerator.server.api import app
from accelerator.server.routes import deploy as deploy_routes
from accelerator.settings import Settings, configure_logging
from etl_migration_core.contracts.spi import IR_SPI_VERSION, PricingProviderInfo
from etl_migration_core.host import PluginHost
from etl_migration_core.pricing.registry import (
    AZURE_RETAIL_PRICING_PROFILE,
    AzureRetailPricingProvider,
    PricingProviderRegistry,
)

SAMPLE = Path(__file__).parents[1] / "alteryx-workflows" / "sample_alteryx_workflow.yxmd"


def _json_records(stderr: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in stderr.splitlines() if line.startswith("{")]


@pytest.fixture
def json_logs() -> Iterator[None]:
    configure_logging(Settings(log_format="json"))
    yield
    configure_logging(Settings())


@pytest.mark.usefixtures("json_logs")
def test_worker_thread_logs_carry_the_run_and_job_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def explode(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("engine exploded")

    with RunService(tmp_path / "state") as service:
        run = service.create_run(service.preview(SAMPLE).snapshot_id)
        monkeypatch.setattr("accelerator.runtime.assessment_service.assess_workflow", explode)
        capsys.readouterr()
        service.execute(run.id)
        monkeypatch.undo()
        records = _json_records(capsys.readouterr().err)
        item_fault = next(r for r in records if "Unexpected fault" in str(r["message"]))
        assert item_fault["run_id"] == run.id

        healthy = service.create_run(service.preview(SAMPLE).snapshot_id)
        service.execute(healthy.id)
        job = service.create_generation_job(healthy.id, "notebook")
        capsys.readouterr()
        service.execute_generation_job(job.id)
        job_records = _json_records(capsys.readouterr().err)

    lifecycle = [r for r in job_records if r["logger"] == "accelerator.runtime.runs"]
    assert str(lifecycle[-1]["message"]).startswith(f"Generation job {job.id} completed")
    assert all(r["job_id"] == job.id and r["run_id"] == healthy.id for r in lifecycle)


def test_run_lifecycle_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="accelerator")
    with RunService(tmp_path / "state") as service:
        run = service.create_run(service.preview(SAMPLE).snapshot_id)
        service.execute(run.id)
        queued = service.create_run(service.preview(SAMPLE).snapshot_id)
        service.cancel(queued.id)

    messages = [record.getMessage() for record in caplog.records]
    assert f"Run {run.id} queued: 1 workflows" in messages
    assert f"Run {run.id} started: 1 workflows" in messages
    assert any(message.startswith(f"Run {run.id} completed") for message in messages)
    assert f"Run {queued.id} cancelled" in messages


def _client() -> TestClient:
    return TestClient(
        app,
        base_url="http://localhost",
        headers={"x-accelerator-token": app.state.csrf_token},
    )


def test_state_changes_are_audited_and_listed_newest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with RunService(tmp_path / "state") as service:
        monkeypatch.setattr(app.state, "run_service", service, raising=False)
        client = _client()
        snapshot = service.preview(SAMPLE).snapshot_id
        created = client.post(
            "/api/runs", json={"snapshot_id": snapshot}, headers={"x-request-id": "req-create"}
        ).json()
        service.execute(created["id"])
        job = client.post(f"/api/runs/{created['id']}/jobs").json()
        client.post(f"/api/runs/{created['id']}/jobs/{job['id']}/cancel")
        assert client.post(f"/api/runs/{created['id']}/publications").status_code == 200
        client.put("/api/admin/pricing", json=AZURE_RETAIL_PRICING_PROFILE.model_dump())
        client.delete("/api/admin/pricing")
        service.update_feature_flags(FeatureFlags(estimated_person_days=True))
        queued = client.post("/api/runs", json={"snapshot_id": snapshot}).json()
        client.post(f"/api/runs/{queued['id']}/cancel")

        page = client.get("/api/admin/audit", params={"limit": 3}).json()
        everything = client.get("/api/admin/audit", params={"limit": 50}).json()
        with (
            pytest.raises(sqlite3.DatabaseError, match="append-only"),
            service._connection() as connection,
        ):
            connection.execute("DELETE FROM audit_events")

    actions = [event["action"] for event in reversed(everything["events"])]
    assert actions == [
        "run.create",
        "generation_job.create",
        "generation_job.cancel",
        "publication.publish",
        "pricing.update",
        "pricing.reset",
        "feature_flags.update",
        "run.create",
        "run.cancel",
    ]
    assert everything["total"] == 9
    assert [event["action"] for event in page["events"]] == [
        "run.cancel",
        "run.create",
        "feature_flags.update",
    ]
    first = everything["events"][-1]
    assert (first["actor"], first["request_id"], first["run_id"]) == (
        "local",
        "req-create",
        created["id"],
    )
    assert first["details"]["snapshot_id"] == snapshot
    assert everything["events"][2]["details"]["estimated_person_days"] is True


def test_deployment_dispatch_is_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Dispatcher:
        def deploy(self, **_kwargs: object) -> GitHubDeploymentResult:
            return GitHubDeploymentResult(
                deployment_id="d1",
                repository="org/repo",
                workflow_file=".github/workflows/deploy.yml",
                ref="main",
                target="notebook",
            )

    with RunService(tmp_path / "state") as service:
        monkeypatch.setattr(app.state, "run_service", service, raising=False)
        monkeypatch.setattr(
            deploy_routes,
            "_plan_deployment_dispatch",
            lambda *_args, **_kwargs: ("notebook", "a", None),
        )
        monkeypatch.setattr(
            GitHubDeploymentService, "from_environment", classmethod(lambda _cls: Dispatcher())
        )
        deploy_routes.deploy_with_github(
            "a" * 32,
            GitHubDeploymentSelection(
                repository_url="https://github.com/org/repo",
                source_workflow="orders.yxmd",
                target="notebook",
            ),
        )
        event = service.audit_events().events[0]

    assert (event.action, event.run_id) == ("deployment.dispatch", "a" * 32)
    assert event.details == {
        "outcome": "dispatched",
        "provider": "github",
        "publication_digest": None,
        "target": "notebook",
    }


def test_server_token_callers_are_the_audit_actor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_MODE", "server")
    monkeypatch.setenv("ACCELERATOR_API_TOKEN", "server-secret")
    with RunService(tmp_path / "state") as service:
        service.reset_org_pricing_profile()
        event = service.audit_events().events[0]
    assert (event.actor, event.action) == ("server-token", "pricing.reset")


def test_metrics_are_opt_in_and_rendered_as_prometheus_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with RunService(tmp_path / "state") as service:
        monkeypatch.setattr(app.state, "run_service", service, raising=False)
        run = service.create_run(service.preview(SAMPLE).snapshot_id)
        service.execute(run.id)
        service.create_run(service.preview(SAMPLE).snapshot_id)
        client = TestClient(app, base_url="http://localhost")
        disabled = client.get("/metrics")
        monkeypatch.setenv("ACCELERATOR_METRICS", "1")
        enabled = client.get("/metrics")

    assert disabled.status_code == 404
    assert enabled.status_code == 200
    assert enabled.headers["content-type"].startswith("text/plain; version=0.0.4")
    body = enabled.text
    assert 'accelerator_queue_depth{kind="run",status="queued"} 1' in body
    assert 'accelerator_runs_finished_total{status="completed"}' in body
    assert 'accelerator_run_duration_seconds_bucket{status="completed",le="+Inf"}' in body
    assert "# TYPE accelerator_run_failures_total counter" in body


class FlakyOrgPricing:
    """Healthy during registration, then its metadata call starts failing."""

    spi_version = IR_SPI_VERSION
    provider_id = "flaky-org"
    display_name = "Flaky Org"
    provider_version = "1.0"

    def __init__(self) -> None:
        self.calls = 0

    def info(self) -> PricingProviderInfo:
        self.calls += 1
        if self.calls > 1:
            raise RuntimeError("pricing backend unavailable")
        return PricingProviderInfo(
            provider_id=self.provider_id,
            display_name=self.display_name,
            provider_version=self.provider_version,
            pricing_basis="Org net",
            region="westeurope",
            currency="USD",
            is_org_discount=True,
        )

    def pricing_profile(self):  # type: ignore[no-untyped-def]
        return AZURE_RETAIL_PRICING_PROFILE.model_copy(
            update={"provider_id": self.provider_id, "is_org_discount": True}
        )


def test_plugin_host_skips_and_reports_a_faulting_pricing_provider(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = PricingProviderRegistry((AzureRetailPricingProvider(), FlakyOrgPricing()))

    catalog = PluginHost(pricing=registry).catalog()

    assert [item.provider_id for item in catalog.pricing] == ["azure-retail-list"]
    fault = next(d for d in catalog.diagnostics if d.code == "PRICING_PROVIDER_FAULT")
    assert "flaky-org faulted during describe" in fault.message
    assert "pricing backend unavailable" in fault.message
    assert any("Pricing provider flaky-org faulted" in r.getMessage() for r in caplog.records)
