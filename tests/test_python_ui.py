"""End-to-end tests for the FastAPI + Jinja2 + HTMX Python analyst UI."""

from __future__ import annotations

import io
import json
import re
import shutil
import time
import zipfile
from collections.abc import Callable
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import pytest
from fastapi.testclient import TestClient

from accelerator.intake import sharepoint
from accelerator.server.api import app
from accelerator.ui.routes import intake as ui_intake_routes

ROOT = Path(__file__).parents[1]


class _TextNodeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.lengths: list[int] = []

    def handle_data(self, data: str) -> None:
        if text := data.strip():
            self.lengths.append(len(text))


def test_python_ui_shell_and_static_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("ACCELERATOR_WEB_ROOT", raising=False)
    with TestClient(app, base_url="http://localhost") as client:
        home = client.get("/")
        assert home.status_code == 200
        csp = home.headers["content-security-policy"]
        assert "script-src 'self';" in csp
        assert "frame-ancestors 'none'" in csp
        assert home.headers["x-frame-options"] == "DENY"
        assert "onclick=" not in home.text
        assert 'data-action="set-nav"' in home.text
        assert '<div id="root">' in home.text
        assert "/assets/htmx.min.js" in home.text
        assert "/assets/app.css" in home.text
        assert "/assets/app.js" in home.text
        assert "New Assessment Intake" in home.text
        assert "Assessment Source" in home.text
        assert home.text.count("Source Family") == 1
        assert 'name="intake_method"' in home.text
        assert 'data-intake-panel="files"' in home.text
        assert 'data-intake-panel="sharepoint"' not in home.text
        assert "Local path" not in home.text
        assert "Auto-detect" not in home.text
        assert "Databricks (.xlsx)" in home.text
        assert "Upload Files or Folder" in home.text

        for asset in ("/assets/htmx.min.js", "/assets/app.css", "/assets/app.js"):
            res = client.get(asset)
            assert res.status_code == 200
            assert len(res.content) > 100
        assert ".nav-btn[hidden]" in client.get("/assets/app.css").text


def test_python_ui_admin_persists_and_enforces_feature_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))

    with TestClient(app, base_url="http://localhost") as client:
        admin = client.get("/ui/admin/features")
        assert admin.status_code == 200
        assert "Feature Administration" in admin.text
        assert "Fabric Capacity Planning" in admin.text
        assert "Fabric Deployment" in admin.text
        assert "Technical Details" in admin.text
        assert "Offline Dashboard" in admin.text
        assert "Migration Plan" in admin.text
        assert "SharePoint Folder Intake" in admin.text
        assert "Estimated Person Days" in admin.text
        assert "Feature Administration Button" in admin.text
        assert "Back to workbench" in admin.text
        assert 'aria-label="Primary navigation"' not in admin.text
        assert "Active Assessment Run" not in admin.text
        assert "Business Domain" not in admin.text
        admin_link_control = re.search(
            r'<input id="feature-feature_administration_link"[^>]+>',
            admin.text,
        )
        assert admin_link_control is not None
        assert "checked" not in admin_link_control.group()
        effort_control = re.search(
            r'<input id="feature-estimated_person_days"[^>]+>',
            admin.text,
        )
        assert effort_control is not None
        assert "checked" not in effort_control.group()
        assert "Feature Administration" not in client.get("/").text

        headers = {
            "origin": "http://localhost",
            "x-accelerator-token": app.state.csrf_token,
            "hx-request": "true",
        }
        updated = client.post(
            "/ui/admin/features",
            data={"technical_details": "on"},
            headers=headers,
        )
        assert updated.status_code == 204
        assert updated.headers["hx-redirect"] == "/ui/admin/features"

        home = client.get("/")
        assert "Capacity Sizing" not in home.text
        assert "Fabric Deployment" not in home.text
        assert "Migration Plan" not in home.text
        assert "Technical Details" in home.text
        assert "Feature Administration" not in home.text
        assert 'data-intake-panel="sharepoint"' not in home.text
        primary_nav = re.search(
            r'<nav class="nav" aria-label="Primary navigation">.*?</nav>',
            home.text,
            flags=re.DOTALL,
        )
        assert primary_nav is not None
        assert "Feature Administration" not in primary_nav.group()
        assert client.get("/ui/admin/features").status_code == 200

        assert client.get("/ui/capacity").status_code == 403
        assert client.get("/ui/deployment").status_code == 403
        assert client.get("/ui/plan").status_code == 403
        assert client.get("/api/runs/missing/offline-dashboard").status_code == 403
        assert client.get("/api/runs/missing/capacity").status_code == 403
        assert client.post("/api/runs/missing/previews").status_code == 403
        sharepoint = client.post(
            "/ui/intake/sharepoint",
            data={
                "folder_url": (
                    "https://contoso.sharepoint.com/sites/migrations/"
                    "Shared%20Documents/exports"
                )
            },
            headers=headers,
        )
        assert sharepoint.status_code == 403

    with TestClient(app, base_url="http://localhost") as client:
        persisted = client.get("/ui/admin/features")
        assert persisted.status_code == 200
        assert 'id="feature-capacity_planning"' in persisted.text
        assert 'id="feature-capacity_planning" type="checkbox"' in persisted.text
        capacity_control = re.search(
            r'<input id="feature-capacity_planning"[^>]+>',
            persisted.text,
        )
        assert capacity_control is not None
        assert "checked" not in capacity_control.group()
        technical_control = re.search(
            r'<input id="feature-technical_details"[^>]+>',
            persisted.text,
        )
        assert technical_control is not None
        assert "checked" in technical_control.group()


def test_python_ui_admin_updates_and_resets_org_pricing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))

    with TestClient(app, base_url="http://localhost") as client:
        headers = {
            "origin": "http://localhost",
            "x-accelerator-token": app.state.csrf_token,
            "hx-request": "true",
        }
        initial = client.get("/api/admin/pricing")
        assert initial.status_code == 200
        initial_data = initial.json()
        assert initial_data["enabled"] is True
        assert initial_data["is_customized"] is False
        assert initial_data["active_profile"]["pricing_basis"] == "Org net"

        # Disable org pricing discounts toggle -> switches to Azure Retail list
        disable_toggle = client.post(
            "/ui/admin/features",
            data={
                "capacity_planning": "on",
                "fabric_deployment": "on",
                "technical_details": "on",
                "offline_dashboard": "on",
                "migration_plan": "on",
            },
            headers=headers,
        )
        assert disable_toggle.status_code == 204
        disabled_data = client.get("/api/admin/pricing").json()
        assert disabled_data["enabled"] is False
        assert disabled_data["active_profile"]["pricing_basis"] == "Azure Retail list"

        # Re-enable org pricing discounts toggle -> switches back to Org net
        toggle = client.post(
            "/ui/admin/features",
            data={
                "capacity_planning": "on",
                "fabric_deployment": "on",
                "technical_details": "on",
                "offline_dashboard": "on",
                "migration_plan": "on",
                "sharepoint_folder_intake": "on",
                "org_pricing_discounts": "on",
            },
            headers=headers,
        )
        assert toggle.status_code == 204
        enabled_data = client.get("/api/admin/pricing").json()
        assert enabled_data["enabled"] is True
        assert enabled_data["active_profile"]["pricing_basis"] == "Org net"

        # Reject out-of-range discount (> 100%)
        invalid = client.post(
            "/ui/admin/pricing",
            data={
                "display_name": "Contoso Net Pricing",
                "pricing_basis": "Contoso net",
                "fabric_payg_cu_month_usd": "100.00",
                "fabric_1y_cu_month_usd": "55.00",
                "dbu_discount_pct": "150",
                "vm_payg_discount_pct": "25",
                "vm_ri_discount_pct": "10",
            },
            headers=headers,
        )
        assert invalid.status_code == 422
        assert "DBU discount must be between 0 and 100%" in invalid.text

        # Save valid custom organization discounts
        saved = client.post(
            "/ui/admin/pricing",
            data={
                "display_name": "Contoso Net Pricing",
                "pricing_basis": "Contoso net",
                "fabric_payg_cu_month_usd": "110.00",
                "fabric_1y_cu_month_usd": "60.00",
                "dbu_discount_pct": "35.5",
                "vm_payg_discount_pct": "25.0",
                "vm_ri_discount_pct": "12.0",
            },
            headers=headers,
        )
        assert saved.status_code == 204
        assert saved.headers["hx-redirect"] == "/ui/admin/features?pricing_saved=true"

    # Confirm persistence across server restart and reset back to plugin default
    with TestClient(app, base_url="http://localhost") as client:
        headers = {
            "origin": "http://localhost",
            "x-accelerator-token": app.state.csrf_token,
            "hx-request": "true",
        }
        persisted = client.get("/api/admin/pricing").json()
        assert persisted["is_customized"] is True
        assert persisted["active_profile"]["display_name"] == "Contoso Net Pricing"
        assert persisted["active_profile"]["pricing_basis"] == "Contoso net"
        assert persisted["active_profile"]["fabric_payg_cu_month_usd"] == pytest.approx(110.0)
        assert persisted["active_profile"]["fabric_1y_cu_month_usd"] == pytest.approx(60.0)
        assert persisted["active_profile"]["dbu_discount"] == pytest.approx(0.355)
        assert persisted["active_profile"]["vm_payg_discount"] == pytest.approx(0.25)
        assert persisted["active_profile"]["vm_ri_discount"] == pytest.approx(0.12)

        reset = client.post("/ui/admin/pricing/reset", headers=headers)
        assert reset.status_code == 204
        assert reset.headers["hx-redirect"] == "/ui/admin/features?pricing_reset=true"
        reverted = client.get("/api/admin/pricing").json()
        assert reverted["is_customized"] is False
        assert reverted["active_profile"]["pricing_basis"] == "Org net"
        assert reverted["active_profile"]["dbu_discount"] == pytest.approx(0.496)


def test_python_ui_end_to_end_intake_to_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ACCELERATOR_ARTIFACT_DIR", str(tmp_path / "generated-fabric-workflows"))
    monkeypatch.delenv("ACCELERATOR_WEB_ROOT", raising=False)
    sample_file = ROOT / "alteryx-workflows" / "01_low_clean_orders.yxmd"

    with TestClient(app, base_url="http://localhost") as client:
        csrf = app.state.csrf_token
        headers = {"origin": "http://localhost", "x-accelerator-token": csrf}

        # 1. Local intake preview
        preview = client.post(
            "/ui/intake/local",
            data={"path": str(sample_file), "source_family": "alteryx"},
            headers=headers,
        )
        assert preview.status_code == 200
        assert "Snapshot Discovery Preview" in preview.text
        assert "01_low_clean_orders.yxmd" in preview.text

        # Extract snapshot_id from hidden input
        marker = 'name="snapshot_id" value="'
        start = preview.text.index(marker) + len(marker)
        snapshot_id = preview.text[start : preview.text.index('"', start)]

        # 2. Confirm and assess
        started = client.post(
            "/ui/runs/start",
            data={"snapshot_id": snapshot_id},
            headers=headers,
        )
        assert started.status_code == 200

        # Wait for the background worker to complete the run (matching HTMX polling)
        run_id = app.state.run_service.list_runs(limit=5, offset=0)[0][0].id
        progress = client.get(f"/ui/runs/{run_id}/progress")
        deadline = time.monotonic() + 10.0
        while "Portfolio Overview" not in progress.text and time.monotonic() < deadline:
            time.sleep(0.05)
            progress = client.get(f"/ui/runs/{run_id}/progress")
        assert progress.status_code == 200
        assert "Portfolio Overview" in progress.text
        assert "Leadership Recommendation" in progress.text
        assert "Projected F-SKU" in progress.text
        assert "hx-swap-oob" in progress.text
        assert "static mapping" in progress.text

        # 3b. Migration Plan tab
        plan = client.get(f"/ui/plan?run_id={run_id}")
        assert plan.status_code == 200
        assert "Evidence-Based Migration Plan" in plan.text
        # Effort sensitivity sits behind the estimated_person_days flag, which defaults off.
        assert "Delivery Capacity Sensitivity" not in plan.text

        # 4. Workflows register + 6-tab drawer (distinct Source DAG vs Fabric Design)
        workflows = client.get(f"/ui/workflows?run_id={run_id}")
        assert workflows.status_code == 200
        assert "01_low_clean_orders.yxmd" in workflows.text

        for tab in ("summary", "source", "fabric", "risk", "validation", "deployment"):
            drawer = client.get(f"/ui/runs/{run_id}/workflows/0/drawer?tab={tab}")
            assert drawer.status_code == 200
            if tab == "source":
                assert "<svg " in drawer.text
                assert "Find / Next" in drawer.text
                assert "dag-inspector" in drawer.text
            elif tab == "fabric":
                assert "Target Architecture Interpretation" in drawer.text
                assert "Tool-to-Fabric Mapping Strategy" in drawer.text
                assert "<svg " not in drawer.text
            elif tab == "risk":
                assert "Static Risk Profile" in drawer.text

        # 5. Technical Details all 6 registers
        for reg in ("tools", "expressions", "endpoints", "dependencies", "findings", "connections"):
            tech = client.get(f"/ui/technical?run_id={run_id}&register={reg}")
            assert tech.status_code == 200

        # 6. Capacity Sizing GET + per-workflow editable POST recalculation
        cap_get = client.get(f"/ui/capacity?run_id={run_id}")
        assert cap_get.status_code == 200
        assert "Fabric Capacity Estimate" in cap_get.text
        assert "unconfirmed" not in cap_get.text.lower()
        assert 'name="wf_refresh_0"' in cap_get.text
        assert 'name="wf_rows_0"' in cap_get.text

        cap_post = client.post(
            "/ui/capacity",
            data={
                "run_id": run_id,
                "days_per_month": "30",
                "target_utilization": "0.75",
                "active_users_per_day": "5",
                "burst_window_minutes": "10",
                "spark_billing_mode": "autoscale",
                "wf_path_0": "01_low_clean_orders.yxmd",
                "wf_refresh_0": "60",
                "wf_rows_0": "50000",
            },
            headers=headers,
        )
        assert cap_post.status_code == 200
        assert 'value="30"' in cap_post.text
        assert 'value="50000"' in cap_post.text
        assert "Saved and recalculated capacity" in cap_post.text
        assert "Preliminary (confirmed)" in cap_post.text

        # 7. Fabric Deployment confirms compiler fit + recommended code preview + dry-run
        deploy = client.get(f"/ui/deployment?run_id={run_id}")
        assert deploy.status_code == 200
        assert "compiler_confirmed" in deploy.text
        assert "Generate Recommended Code" in deploy.text
        assert "Recommended (auto)" in deploy.text
        assert "Fabric Artifact Target" not in deploy.text

        code_preview = client.post(
            "/ui/deployment/preview",
            data={"run_id": run_id, "target": "recommended"},
            headers=headers,
        )
        assert code_preview.status_code == 200
        assert "Recommended Fabric Artifacts" in code_preview.text
        assert "01_low_clean_orders.yxmd" in code_preview.text
        assert "Dataflow Gen2" in code_preview.text

        dry = client.post(
            "/ui/deployment/dry-run",
            data={"run_id": run_id, "workspace_id": "dev-ws"},
            headers=headers,
        )
        assert dry.status_code == 200
        assert "Dry-Run Validation Result" in dry.text


def test_python_ui_enforces_csrf_and_server_mode_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    with TestClient(app, base_url="http://localhost") as client:
        # Missing CSRF token on browser POST is rejected
        rejected = client.post(
            "/ui/intake/local",
            data={"path": "alteryx-workflows"},
            headers={"origin": "http://localhost"},
        )
        assert rejected.status_code == 403

    monkeypatch.setenv("ACCELERATOR_MODE", "server")
    monkeypatch.setenv("ACCELERATOR_API_TOKEN", "top-secret-token")
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/ui/intake").status_code == 401
        ok = client.get(
            "/ui/intake",
            headers={"Authorization": "Bearer top-secret-token"},
        )
        assert ok.status_code == 200


def test_python_ui_downloads_offline_portfolio_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    source = tmp_path / "portfolio"
    source.mkdir()
    fixtures = ROOT / "tests" / "fixtures" / "powercenter"
    shutil.copy2(fixtures / "basic_repository.xml", source / "basic_repository.xml")
    shutil.copy2(
        fixtures / "router_validation_repository.xml",
        source / "router_validation_repository.xml",
    )

    with TestClient(app, base_url="http://localhost") as client:
        csrf = app.state.csrf_token
        headers = {"origin": "http://localhost", "x-accelerator-token": csrf}
        preview = client.post(
            "/ui/intake/local",
            data={"path": str(source), "source_family": "informatica"},
            headers=headers,
        )
        assert preview.status_code == 200
        assert "Snapshot Discovery Preview" in preview.text
        marker = 'name="snapshot_id" value="'
        start = preview.text.index(marker) + len(marker)
        snapshot_id = preview.text[start : preview.text.index('"', start)]
        assignment_keys = re.findall(
            r'name="assignment_key_\d+" value="([^"]+)"',
            preview.text,
        )
        assert len(assignment_keys) == 2
        started = client.post(
            "/ui/runs/start",
            data={
                "snapshot_id": snapshot_id,
                "assignment_count": "2",
                "assignment_key_0": assignment_keys[0],
                "business_domain_0": "Finance",
                "business_owner_0": "Data Engineering",
                "assignment_key_1": assignment_keys[1],
                "business_domain_1": "Sales",
                "business_owner_1": "Analytics",
            },
            headers=headers,
        )
        assert started.status_code == 200

        run_id = app.state.run_service.list_runs(limit=1, offset=0)[0][0].id
        deadline = time.monotonic() + 10.0
        run = app.state.run_service.get_run(run_id)
        while run.status not in {"completed", "failed"} and time.monotonic() < deadline:
            time.sleep(0.05)
            run = app.state.run_service.get_run(run_id)
        assert run.status == "completed", run.error

        capacity = client.get(f"/ui/capacity?run_id={run_id}")
        assert capacity.status_code == 200
        assert "Projected F-SKU (Balanced):" in capacity.text
        assert "Optimized" not in capacity.text
        assert "Recommended capacity" not in capacity.text
        assert "Optimized · Recommended" not in capacity.text
        assert '<div class="kpi-label">\n      Smoothed Minimum\n    </div>' in capacity.text
        assert "Balanced" in capacity.text
        assert "Peak" in capacity.text
        assert "Organization Commercial Pricing" in capacity.text
        assert "1-year" in capacity.text

        workflow_register = client.get(f"/ui/workflows?run_id={run_id}")
        assert workflow_register.status_code == 200
        assert "Implementation Route" in workflow_register.text
        assert "Recommended Target" not in workflow_register.text

        portfolio = client.get(f"/ui/portfolio?run_id={run_id}")
        assert portfolio.status_code == 200
        assert '<div class="kpi-label">Native-Ready</div>' not in portfolio.text
        assert "Dataflow, Notebook, or Pipeline route" not in portfolio.text
        assert "Routing basis: static mapping" in portfolio.text
        assert "Confirm Fabric Fit" in portfolio.text
        assert f'/api/runs/{run_id}/offline-dashboard' in portfolio.text
        evidence_gap = re.search(
            r"<h3>Assessment Confidence.*?</div>",
            portfolio.text,
            flags=re.DOTALL,
        )
        assert evidence_gap is not None
        text_nodes = _TextNodeParser()
        text_nodes.feed(evidence_gap.group())
        assert text_nodes.lengths
        assert max(text_nodes.lengths) <= 256

        dashboard = client.get(f"/api/runs/{run_id}/offline-dashboard")
        repeated_dashboard = client.get(f"/api/runs/{run_id}/offline-dashboard")

        deploy = client.get(f"/ui/deployment?run_id={run_id}")
        assert deploy.status_code == 200
        assert "compiler_confirmed" in deploy.text
        confirmed_portfolio = client.get(f"/ui/portfolio?run_id={run_id}")
        assert confirmed_portfolio.status_code == 200
        assert "Leadership Recommendation" in confirmed_portfolio.text
        assert "Routing basis:" not in confirmed_portfolio.text
        assert "Fabric targets, waves, and effort reflect compiler-confirmed routes." not in (
            confirmed_portfolio.text
        )
        assert "Confirm Fabric Fit" not in confirmed_portfolio.text

        flags = app.state.run_service.feature_flags().model_copy(
            update={"estimated_person_days": False}
        )
        app.state.run_service.update_feature_flags(flags)
        hidden_effort_portfolio = client.get(f"/ui/portfolio?run_id={run_id}")
        hidden_effort_workflows = client.get(f"/ui/workflows?run_id={run_id}")
        hidden_effort_plan = client.get(f"/ui/plan?run_id={run_id}")
        hidden_effort_drawer = client.get(
            f"/ui/runs/{run_id}/workflows/0/drawer?tab=summary"
        )
        offline_flags = flags.model_copy(
            update={
                "capacity_planning": False,
                "fabric_deployment": False,
                "technical_details": False,
                "migration_plan": False,
            }
        )
        app.state.run_service.update_feature_flags(offline_flags)
        disabled_feature_portfolio = client.get(f"/ui/portfolio?run_id={run_id}")
        disabled_deployment_drawer = client.get(
            f"/ui/runs/{run_id}/workflows/0/drawer?tab=fabric"
        )
        hidden_effort_dashboard = client.get(
            f"/api/runs/{run_id}/offline-dashboard"
        )
        assert "Estimated Remaining Effort" not in hidden_effort_portfolio.text
        assert "Effort (d)" not in hidden_effort_workflows.text
        assert "remaining person-day estimates" not in hidden_effort_plan.text
        assert "Remaining Effort Allocation" not in hidden_effort_plan.text
        assert "Delivery Capacity Sensitivity" not in hidden_effort_plan.text
        assert "Effort (d)" not in hidden_effort_plan.text
        assert '<div class="kpi-label">Effort</div>' not in hidden_effort_drawer.text
        assert "Projected F-SKU" not in disabled_feature_portfolio.text
        assert "Migration Wave Summary" not in disabled_feature_portfolio.text
        assert "calibrate effort" not in disabled_feature_portfolio.text
        assert "Capacity Sizing" not in disabled_feature_portfolio.text
        assert "Fabric Design" in disabled_deployment_drawer.text
        assert "Fabric Deployment" not in disabled_deployment_drawer.text

    assert dashboard.status_code == 200
    assert dashboard.headers["content-type"] == "application/zip"
    assert dashboard.headers["x-routing-basis"] == "static_mapping"
    assert (
        dashboard.headers["content-disposition"]
        == f'attachment; filename="portfolio-assessment-{run_id}.zip"'
    )
    assert dashboard.content == repeated_dashboard.content
    with zipfile.ZipFile(io.BytesIO(dashboard.content)) as archive:
        assert archive.testzip() is None
        assert archive.namelist() == [
            "index.html",
            "README.txt",
            "data/assessment.json",
            "data/workflows.csv",
            "data/capacity.json",
        ]
        offline_html = archive.read("index.html").decode()
        assert "Portfolio Assessment Dashboard" in offline_html
        assert "Offline · Self-contained" in offline_html
        assert "Leadership recommendation" in offline_html
        assert "Insights &amp; Risks" not in offline_html
        assert "Decision brief" in offline_html
        assert "Leadership scorecard" in offline_html
        assert "Needs attention only" in offline_html
        assert "Business domain readiness" in offline_html
        assert "Source estate breakdown" in offline_html
        assert "Assessment confidence &amp; evidence gaps" in offline_html
        assert "Wave exit gates &amp; governance criteria" in offline_html
        assert "Parse failures" in offline_html
        assert "Technical Inventory" in offline_html
        assert "Effort profile" not in offline_html
        assert "Assessment provenance" in offline_html
        assert "Tool compatibility register" in offline_html
        assert "Fabric target component register" in offline_html
        assert "Data source register" in offline_html
        assert "Dependency register" in offline_html
        assert "Capacity scenarios" in offline_html
        assert "Model details" in offline_html
        assert "Workflow demand inputs" in offline_html
        assert 'id="kpi-native"' not in offline_html
        assert "Optimized · Recommended" not in offline_html
        assert "Recommended SKU" not in offline_html
        assert "<th>Fabric SKU</th>" in offline_html
        assert "Workflow details" in offline_html
        assert "Fabric recommendation" in offline_html
        assert "Selected workflow detail sections" in offline_html
        assert "Tool Composition" in offline_html
        assert "Source Diagram" in offline_html
        assert "Source workflow diagram" in offline_html
        assert "Fabric Design" in offline_html
        assert "Recommended Fabric design" in offline_html
        assert "Tool-to-Fabric mapping" in offline_html
        assert '"sourceDiagram": {' in offline_html
        assert '"fabricDesign":' in offline_html
        assert '"name": "filter"' in offline_html
        assert "Relationships" not in offline_html
        assert "Complexity score" in offline_html
        assert "Migration placement" in offline_html
        assert "Assessment scope" in offline_html
        assert "Clear filters" in offline_html
        assert "All business domains" in offline_html
        assert "All business owners" in offline_html
        assert 'id="business-domain-filter"' in offline_html
        assert 'id="business-owner-filter"' in offline_html
        assert "Finance" in offline_html
        assert "Data Engineering" in offline_html
        assert "capacityByDomain" in offline_html
        assert '"failures": []' in offline_html
        assert 'role="tab"' in offline_html
        assert "Overview" in offline_html
        assert "Workflows" in offline_html
        assert "Migration Waves" in offline_html
        assert "Wave summary" in offline_html
        assert "Capacity" in offline_html
        assert "Evidence &amp; Gaps" not in offline_html
        assert run_id in offline_html
        assert "<script src=" not in offline_html
        assert "<link rel=\"stylesheet\"" not in offline_html
        assessment = json.loads(archive.read("data/assessment.json"))
        assert assessment["workflow_count"] == 2
        assert "wf_orders" in offline_html
        assert "wf_STG_Ledger_Validation" in offline_html
        assert archive.read("data/workflows.csv").decode().startswith(
            "Workflow,Business Domain,Business Owner,Tools,Complexity,Target\r\n"
        )
        assert isinstance(json.loads(archive.read("data/capacity.json")), dict)

    assert hidden_effort_dashboard.status_code == 200
    with zipfile.ZipFile(io.BytesIO(hidden_effort_dashboard.content)) as archive:
        hidden_effort_html = archive.read("index.html").decode()
        hidden_effort_csv = archive.read("data/workflows.csv").decode()
    assert "Effort profile" not in hidden_effort_html
    assert "Remaining effort" not in hidden_effort_html
    assert "<th>Effort</th>" not in hidden_effort_html
    assert '"estimatedEffortDays": null' in hidden_effort_html
    assert "Remaining effort days" not in hidden_effort_csv
    assert 'id="tab-inventory"' not in hidden_effort_html, "technical_details is disabled"
    assert 'id="tab-capacity-button"' not in hidden_effort_html
    assert 'id="tab-waves-button"' not in hidden_effort_html
    assert 'id="detail-source-diagram-button"' not in hidden_effort_html
    assert 'id="detail-fabric-design-button"' in hidden_effort_html
    rendered_ids = set(re.findall(r'id="([^"]+)"', hidden_effort_html))
    tab_controls = re.findall(
        r'<button[^>]+role="tab"[^>]+aria-controls="([^"]+)"',
        hidden_effort_html,
    )
    assert tab_controls
    assert set(tab_controls) <= rendered_ids


def test_python_ui_previews_sharepoint_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    sample_file = ROOT / "tests" / "fixtures" / "powercenter" / "basic_repository.xml"
    received_urls: list[str] = []

    def fake_stage(folder_url: str, sandbox: Path) -> list[Path]:
        received_urls.append(folder_url)
        destination = sandbox / sample_file.name
        destination.write_bytes(sample_file.read_bytes())
        return [destination]

    monkeypatch.setattr(ui_intake_routes, "stage_sharepoint_folder", fake_stage)
    with TestClient(app, base_url="http://localhost") as client:
        service = app.state.run_service
        service.update_feature_flags(
            service.feature_flags().model_copy(update={"sharepoint_folder_intake": True})
        )
        intake = client.get("/ui/intake")
        assert intake.status_code == 200
        assert 'hx-post="/ui/intake/sharepoint"' in intake.text
        assert "SharePoint Folder URL" in intake.text
        assert "opens your default browser for Microsoft sign-in" in intake.text
        assert "Sign in, Import &amp; Preview" in intake.text
        assert re.search(r'value="files"[^>]+checked', intake.text)

        csrf = app.state.csrf_token
        preview = client.post(
            "/ui/intake/sharepoint",
            data={
                "folder_url": (
                    "https://contoso.sharepoint.com/sites/migrations/"
                    "Shared%20Documents/exports"
                ),
                "source_family": "informatica",
            },
            headers={"origin": "http://localhost", "x-accelerator-token": csrf},
        )

    assert preview.status_code == 200
    assert "Snapshot Discovery Preview" in preview.text
    assert sample_file.name in preview.text
    assert re.search(r'value="sharepoint"[^>]+checked', preview.text)
    assert re.search(
        r'id="intake-panel-sharepoint"[^>]+data-intake-panel="sharepoint"[^>]*>',
        preview.text,
    )
    assert received_urls == [
        "https://contoso.sharepoint.com/sites/migrations/Shared%20Documents/exports"
    ]


@pytest.mark.parametrize("sheet_name", ["Job Inputs2", "Uploaded Telemetry"])
def test_python_ui_previews_databricks_workbook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    databricks_workbook_factory: Callable[..., Path],
    sheet_name: str,
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    workbook = databricks_workbook_factory(
        tmp_path / "databricks.xlsx",
        [
            {
                "job_name": "orders",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10.5,
                "cost_usd": 3.15,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 4,
                "avg_workers": 2,
            }
        ],
        include_ubs_pricing=True,
        sheet_name=sheet_name,
    )

    with TestClient(app, base_url="http://localhost") as client:
        csrf = app.state.csrf_token
        headers = {"origin": "http://localhost", "x-accelerator-token": csrf}
        with workbook.open("rb") as stream:
            preview = client.post(
                "/ui/intake/upload",
                data={"source_family": "databricks"},
                files={
                    "files": (
                        workbook.name,
                        stream,
                        "application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.sheet",
                    )
                },
                headers=headers,
            )

        assert preview.status_code == 200
        assert "Snapshot Discovery Preview" in preview.text
        assert workbook.name in preview.text
        assert re.search(
            r'value="databricks"[^>]+selected',
            preview.text,
        )
        assert len(
            re.findall(r"data-folder-intake[^>]*hidden", preview.text)
        ) == 2
        assert "Upload File" in preview.text
        assert "Optional Business Metadata" in preview.text
        assert 'name="business_domain_0"' in preview.text
        assert 'name="business_owner_0"' in preview.text
        marker = 'name="snapshot_id" value="'
        start = preview.text.index(marker) + len(marker)
        snapshot_id = preview.text[start : preview.text.index('"', start)]
        started = client.post(
            "/ui/runs/start",
            data={
                "snapshot_id": snapshot_id,
                "assignment_count": "1",
                "assignment_key_0": "orders",
                "business_domain_0": "Sales",
                "business_owner_0": "Data Engineering",
            },
            headers=headers,
        )
        assert started.status_code == 200
        run = app.state.run_service.list_runs(limit=1, offset=0)[0][0]
        app.state.run_service.execute(run.id)
        deadline = time.monotonic() + 5.0
        completed = app.state.run_service.get_run(run.id)
        while completed.status in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.02)
            completed = app.state.run_service.get_run(run.id)
        assert completed.result is not None
        assert completed.result.assessments[0].business_domain == "Sales"
        assert completed.result.assessments[0].business_owner == "Data Engineering"
        capacity = client.get(
            f"/ui/capacity?run_id={run.id}&business_domain=Sales"
        )
        assert "Projected F-SKU (Balanced): F4" in capacity.text
        assert '<div class="kpi-label">Smoothed Minimum</div>' in capacity.text
        assert "Optimized" not in capacity.text
        assert "Recommended capacity" not in capacity.text
        assert "Recommendation rule" not in capacity.text
        assert "Balanced" in capacity.text
        assert "Peak" in capacity.text
        assert "Non-burst reference" in capacity.text
        assert "1-year reserved capacity" in capacity.text
        assert "$200.00" in capacity.text
        assert "Excel UBS Pricing" in capacity.text
        assert "Databricks compute cost" in capacity.text
        assert "Estimated reservation savings" not in capacity.text
        offline = client.get(f"/api/runs/{run.id}/offline-dashboard")
        assert offline.status_code == 200
        with zipfile.ZipFile(io.BytesIO(offline.content)) as archive:
            offline_html = archive.read("index.html").decode()
        assert "sourceCapacityByDomain" in offline_html
        assert '"Sales"' in offline_html
        assert '"recommended_sku": "F4"' in offline_html
        assert "Jobs" in offline_html
        assert "Technical Inventory" not in offline_html
        assert "Migration Waves" not in offline_html
        assert "Insights &amp; Risks" not in offline_html
        assert "Source Diagram" not in offline_html
        assert "Tool Composition" not in offline_html
        assert "Current Databricks spend (obs.)" in offline_html
        home = client.get(f"/?run_id={run.id}")
        assert "Technical Details" not in home.text
        assert "Databricks capacity estimate" in home.text
        assert "Base fit" not in home.text
        technical = client.get(f"/ui/technical?run_id={run.id}")
        assert "Technical Details Unavailable" in technical.text
        drawer = client.get(
            f"/ui/runs/{run.id}/workflows/0/drawer?tab=source"
        )
        assert drawer.status_code == 200
        assert "Source Workflow" not in drawer.text
        assert "Source Workflow Graph" not in drawer.text
        assert "Fabric Design" in drawer.text
        assert "Fabric Deployment" not in drawer.text
        assert "Recommendation Rationale" in drawer.text
        fabric_design = client.get(
            f"/ui/runs/{run.id}/workflows/0/drawer?tab=fabric"
        )
        assert "Provisional Fabric Notebook design" in fabric_design.text
        assert "Fabric Notebook" in fabric_design.text
        assert "OneLake Lakehouse" in fabric_design.text
        assert "Fabric code generation is not supported" in fabric_design.text

        with workbook.open("rb") as stream:
            mismatch = client.post(
                "/ui/intake/upload",
                data={"source_family": "alteryx"},
                files={
                    "files": (
                        workbook.name,
                        stream,
                        "application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.sheet",
                    )
                },
                headers=headers,
            )

    assert mismatch.status_code == 200
    assert "Selected source family is Alteryx" in mismatch.text
    assert "Snapshot Discovery Preview" not in mismatch.text


def test_databricks_confirm_and_assess_handles_large_forms_and_caches_ir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    """Confirm and Assess supports >333 jobs, preserves source family, and reuses IR cache."""
    workbook = databricks_workbook_factory(
        tmp_path / "many-jobs.xlsx",
        [
            {
                "job_name": f"job_{idx:03d}",
                "start_time": 46000,
                "end_time": 46000 + 1 / 48,
                "dbus": 1.0,
                "cost_usd": 0.3,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 2,
                "avg_workers": 1.5,
            }
            for idx in range(360)
        ],
        include_ubs_pricing=True,
    )

    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ACCELERATOR_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        headers = {
            "origin": "http://127.0.0.1",
            "x-accelerator-token": app.state.csrf_token,
        }
        with workbook.open("rb") as stream:
            upload = client.post(
                "/ui/intake/upload",
                data={"source_family": "databricks"},
                files={
                    "files": (
                        workbook.name,
                        stream,
                        "application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.sheet",
                    )
                },
                headers=headers,
            )
        assert upload.status_code == 200
        assert 'id="confirm-assess-btn"' in upload.text
        assert 'hx-indicator="#confirm-assess-indicator"' in upload.text
        assert 'hx-disabled-elt="#confirm-assess-btn"' in upload.text
        assert 'name="source_family" value="databricks"' in upload.text

        snap_match = re.search(r'name="snapshot_id" value="([0-9a-f]+)"', upload.text)
        assert snap_match is not None
        snapshot_id = snap_match.group(1)

        # Error path preserves databricks source_family instead of resetting to alteryx
        bad_start = client.post(
            "/ui/runs/start",
            data={
                "snapshot_id": snapshot_id,
                "source_family": "databricks",
                "assignment_count": "1",
                "assignment_key_0": "unknown_job_key",
                "business_domain_0": "Finance",
            },
            headers=headers,
        )
        assert bad_start.status_code == 200
        assert "Unknown workflow assignment key" in bad_start.text
        assert 'name="source_family" value="databricks"' in bad_start.text

        # Submit all 360 jobs (1,083 form fields > Starlette's default 1,000 limit)
        form_data: dict[str, str] = {
            "snapshot_id": snapshot_id,
            "source_family": "databricks",
            "assignment_count": "360",
        }
        for idx in range(360):
            form_data[f"assignment_key_{idx}"] = f"job_{idx:03d}"
            form_data[f"business_domain_{idx}"] = "Finance" if idx == 0 else ""
            form_data[f"business_owner_{idx}"] = ""
        started = client.post("/ui/runs/start", data=form_data, headers=headers)
        assert started.status_code == 200
        assert "Assessment Run" in started.text
        assert "banner-err" not in started.text
        assert len(app.state.run_service._parsed.memory) == 1



def test_python_ui_reports_databricks_parse_errors_inline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    empty_workbook = databricks_workbook_factory(
        tmp_path / "empty-runs.xlsx",
        [],
        sheet_name="Custom Empty",
    )

    with TestClient(app, base_url="http://localhost") as client:
        csrf = app.state.csrf_token
        headers = {"origin": "http://localhost", "x-accelerator-token": csrf}
        with empty_workbook.open("rb") as stream:
            response = client.post(
                "/ui/intake/upload",
                data={"source_family": "databricks"},
                files={
                    "files": (
                        empty_workbook.name,
                        stream,
                        "application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.sheet",
                    )
                },
                headers=headers,
            )

    assert response.status_code == 200
    assert "Custom Empty must contain at least one job row" in response.text
    assert "Snapshot Discovery Preview" not in response.text


def test_python_ui_filters_databricks_portfolio_by_business_domain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    databricks_workbook_factory: Callable[
        [Path, list[dict[str, str | int | float | None]]],
        Path,
    ],
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    workbook = databricks_workbook_factory(
        tmp_path / "domains.xlsx",
        [
            {
                "job_name": "orders",
                "business_domain": "Sales",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 5,
                "cost_usd": 1,
                "driver_node_type": "Standard_D4ads_v5",
                "max_workers": 2,
                "avg_workers": 1,
            },
            {
                "job_name": "ledger",
                "business_domain": "Finance",
                "start_time": 46000 + 0.5 / 24,
                "end_time": 46000 + 2 / 24,
                "dbus": 8,
                "cost_usd": 2,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 3,
                "avg_workers": 2,
            },
        ],
    )
    with TestClient(app, base_url="http://localhost") as client:
        preview = app.state.run_service.preview(workbook)
        run = app.state.run_service.create_run(preview.snapshot_id)
        app.state.run_service.execute(run.id)

        home = client.get(f"/?run_id={run.id}&business_domain=Sales")
        assert home.status_code == 200
        assert '<option value="Sales" selected>' in home.text
        assert '<option value="Finance"' in home.text

        workflows = client.get(
            f"/ui/workflows?run_id={run.id}&business_domain=Sales"
        )
        assert "orders" in workflows.text
        assert "ledger" not in workflows.text

        plan = client.get(f"/ui/plan?run_id={run.id}&business_domain=Finance")
        assert "ledger" in plan.text
        assert "orders" not in plan.text

        capacity = client.get(
            f"/ui/capacity?run_id={run.id}&business_domain=Finance"
        )
        assert "Projected F-SKU (Balanced): F4" in capacity.text
        assert "Optimized" not in capacity.text
        assert "Recommended capacity" not in capacity.text
        assert "Job runs analyzed" in capacity.text
        assert "Job runs excluded" in capacity.text


def test_python_ui_displays_databricks_invalid_rows_and_excludes_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    workbook = databricks_workbook_factory(
        tmp_path / "databricks-invalid-rows.xlsx",
        [
            {
                "job_name": "orders",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 10,
                "cost_usd": 3,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 3,
                "avg_workers": 2,
            },
            # Incomplete row -> ignored
            {"driver_node_type": "Standard_E8ads_v6"},
            # Invalid VM SKU -> auto-excluded
            {
                "job_name": "bad_sku_job",
                "start_time": 46000,
                "end_time": 46000 + 1 / 24,
                "dbus": 50,
                "cost_usd": 15,
                "driver_node_type": "Standard_Unknown_v9",
                "max_workers": 2,
                "avg_workers": 1,
            },
            # Zero duration -> auto-excluded
            {
                "job_name": "zero_duration_job",
                "start_time": "2026-09-15 04:00:00",
                "end_time": "2026-09-15 04:00:00",
                "dbus": 5,
                "cost_usd": 1,
                "driver_node_type": "Standard_E8ads_v6",
                "max_workers": 1,
                "avg_workers": 1,
            },
        ],
        include_ubs_pricing=True,
    )
    with TestClient(app, base_url="http://localhost") as client:
        preview = app.state.run_service.preview(workbook)
        run = app.state.run_service.create_run(preview.snapshot_id)
        app.state.run_service.execute(run.id)

        api_capacity = client.get(f"/api/runs/{run.id}/source-capacity")
        assert api_capacity.status_code == 200
        payload = api_capacity.json()[0]
        assert payload["modeled_count"] == 1
        assert payload["excluded_count"] == 2
        assert payload["summary_metrics"]["incomplete_runs"] == 1
        assert payload["summary_metrics"]["pricing_included"] == "true"
        assert len(payload["excluded_rows"]) == 2

        capacity = client.get(f"/ui/capacity?run_id={run.id}")
        assert capacity.status_code == 200
        assert "2 invalid rows auto-excluded" in capacity.text
        assert "1 incomplete input row ignored" in capacity.text
        assert "Excluded Invalid Rows" in capacity.text
        assert "bad_sku_job" in capacity.text
        assert "Unmapped driver VM SKU - auto-excluded" in capacity.text
        assert "zero_duration_job" in capacity.text
        assert "Zero/negative duration - auto-excluded" in capacity.text
        assert "$200.00" in capacity.text
        assert "Export Invalid Rows CSV" in capacity.text
        assert "Total with 3-year VM rates" in capacity.text

        invalid_csv = client.get(
            f"/api/runs/{run.id}/source-capacity/invalid-rows.csv"
        )
        assert invalid_csv.status_code == 200
        assert "text/csv" in invalid_csv.headers["content-type"]
        assert "source_row,job_name,status,reason" in invalid_csv.text
        assert "bad_sku_job" in invalid_csv.text
        assert "Unmapped driver VM SKU - auto-excluded" in invalid_csv.text

        portfolio = client.get(f"/ui/portfolio?run_id={run.id}")
        assert portfolio.status_code == 200
        assert '<div class="kpi-label">Portfolio Scope</div>' in portfolio.text
        assert '<div class="kpi-label">Fabric Build Readiness</div>' in portfolio.text
        assert "Notebook &amp; connection setup required" in portfolio.text
        assert '<div class="kpi-label">Manual Rework / Findings</div>' not in portfolio.text
        assert '<div class="kpi-label">Native-Ready</div>' not in portfolio.text
        assert "Dataflow, Notebook, or Pipeline route" not in portfolio.text
        assert "2 invalid rows auto-excluded" in portfolio.text

        offline = client.get(f"/api/runs/{run.id}/offline-dashboard")
        assert offline.status_code == 200
        with zipfile.ZipFile(io.BytesIO(offline.content)) as archive:
            names = set(archive.namelist())
            assert "data/source-capacity.json" in names
            assert "data/databricks-invalid-rows.csv" in names
            offline_html = archive.read("index.html").decode()
            offline_csv = archive.read("data/databricks-invalid-rows.csv").decode("utf-8-sig")
        assert "invalid_runs" in offline_html
        assert "capacity-excluded-rows" in offline_html
        assert "Download Invalid Rows CSV" in offline_html
        assert "Unmapped driver VM SKU - auto-excluded" in offline_html
        assert "source_row,job_name,status,reason" in offline_csv
        assert "bad_sku_job" in offline_csv


def test_python_ui_displays_sharepoint_error_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    payload = json.dumps(
        {
            "odata.error": {
                "code": "invalidRequest",
                "message": {"value": "The folder path is invalid."},
                "innererror": {"request-id": "11111111-1111-4111-8111-111111111111"},
            }
        }
    ).encode()

    def fake_open(request: Request, *, timeout: float) -> io.BytesIO:
        del timeout
        raise HTTPError(request.full_url, 400, "Bad Request", Message(), io.BytesIO(payload))

    monkeypatch.setattr(
        sharepoint,
        "_acquire_sharepoint_token",
        lambda *_args: "synthetic-token",
    )
    monkeypatch.setattr(sharepoint, "_open", fake_open)
    with TestClient(app, base_url="http://localhost") as client:
        service = app.state.run_service
        service.update_feature_flags(
            service.feature_flags().model_copy(update={"sharepoint_folder_intake": True})
        )
        response = client.post(
            "/ui/intake/sharepoint",
            data={
                "folder_url": (
                    "https://contoso.sharepoint.com/sites/migrations/"
                    "Shared%20Documents/exports"
                )
            },
            headers={
                "origin": "http://localhost",
                "x-accelerator-token": app.state.csrf_token,
            },
        )

    assert response.status_code == 200
    assert "SharePoint could not read the selected folder" in response.text
    assert "HTTP 400" in response.text
    assert "invalidRequest" in response.text
    assert "The folder path is invalid." in response.text
    assert "11111111-1111-4111-8111-111111111111" in response.text


def test_python_ui_browsing_old_assessment_syncs_run_and_resets_stale_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    fixtures = ROOT / "tests" / "fixtures" / "powercenter"
    older_dir = tmp_path / "older"
    newer_dir = tmp_path / "newer"
    older_dir.mkdir()
    newer_dir.mkdir()
    shutil.copy2(fixtures / "basic_repository.xml", older_dir / "basic_repository.xml")
    shutil.copy2(
        fixtures / "router_validation_repository.xml",
        newer_dir / "router_validation_repository.xml",
    )

    with TestClient(app, base_url="http://localhost") as client:
        headers = {
            "origin": "http://localhost",
            "x-accelerator-token": app.state.csrf_token,
        }

        def run_assessment(source_dir: Path, domain: str) -> str:
            preview = client.post(
                "/ui/intake/local",
                data={"path": str(source_dir), "source_family": "informatica"},
                headers=headers,
            )
            assert preview.status_code == 200
            marker = 'name="snapshot_id" value="'
            start = preview.text.index(marker) + len(marker)
            snapshot_id = preview.text[start : preview.text.index('"', start)]
            assignment_keys = re.findall(
                r'name="assignment_key_\d+" value="([^"]+)"',
                preview.text,
            )
            assert assignment_keys
            started = client.post(
                "/ui/runs/start",
                data={
                    "snapshot_id": snapshot_id,
                    "assignment_count": str(len(assignment_keys)),
                    **{f"assignment_key_{i}": k for i, k in enumerate(assignment_keys)},
                    **{f"business_domain_{i}": domain for i in range(len(assignment_keys))},
                },
                headers=headers,
            )
            assert started.status_code == 200
            run_id = app.state.run_service.list_runs(limit=1, offset=0)[0][0].id
            deadline = time.monotonic() + 10.0
            run = app.state.run_service.get_run(run_id)
            while run.status not in {"completed", "failed"} and time.monotonic() < deadline:
                time.sleep(0.05)
                run = app.state.run_service.get_run(run_id)
            assert run.status == "completed", run.error
            return str(run_id)

        older_run_id = run_assessment(older_dir, "Finance")
        newer_run_id = run_assessment(newer_dir, "Sales")
        assert older_run_id != newer_run_id

        # Opening the older run must sync #active-run-select via OOB swap
        older_portfolio = client.get(f"/ui/portfolio?run_id={older_run_id}")
        assert older_portfolio.status_code == 200
        assert 'id="active-run-select"' in older_portfolio.text
        assert 'hx-swap-oob="true"' in older_portfolio.text
        assert f'<option value="{older_run_id}" selected>' in older_portfolio.text
        assert f'<option value="{newer_run_id}" selected>' not in older_portfolio.text
        assert '<option value="Finance" >Finance</option>' in older_portfolio.text

        # Stale domain from the newer run must be reset rather than showing 0 workflows
        stale_portfolio = client.get(
            f"/ui/portfolio?run_id={older_run_id}&business_domain=Sales"
        )
        assert stale_portfolio.status_code == 200
        assert "basic_repository.xml" in stale_portfolio.text
        assert '<option value="Sales"' not in stale_portfolio.text

        stale_workflows = client.get(
            f"/ui/workflows?run_id={older_run_id}&business_domain=Sales"
        )
        assert stale_workflows.status_code == 200
        assert "basic_repository.xml" in stale_workflows.text

        # Missing run ID degrades cleanly instead of HTTP 500
        missing = client.get("/ui/portfolio?run_id=does-not-exist")
        assert missing.status_code == 200
        assert "No assessment run selected." in missing.text


def test_assessment_run_records_display_assessment_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    databricks_workbook_factory: Callable[..., Path],
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ACCELERATOR_ARTIFACT_DIR", str(tmp_path / "artifacts"))

    alteryx_dir = tmp_path / "alteryx"
    alteryx_dir.mkdir()
    (alteryx_dir / "sample.yxmd").write_text(
        """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2023.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput"/>
      <Properties><Configuration><File>orders.csv</File></Configuration></Properties>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
      <Properties><Configuration><File>out.csv</File></Configuration></Properties>
    </Node>
  </Nodes>
  <Connections>
    <Connection>
      <Origin ToolID="1" Connection="Output"/>
      <Destination ToolID="2" Connection="Input"/>
    </Connection>
  </Connections>
</AlteryxDocument>""",
        encoding="utf-8",
    )

    informatica_dir = tmp_path / "informatica"
    informatica_dir.mkdir()
    shutil.copyfile(
        Path(__file__).parent / "fixtures" / "powercenter" / "basic_repository.xml",
        informatica_dir / "basic_repository.xml",
    )

    databricks_dir = tmp_path / "databricks"
    databricks_dir.mkdir()
    databricks_workbook_factory(
        databricks_dir / "jobs.xlsx",
        [
            {
                "job_name": "orders_daily",
                "dbus": 12.5,
                "cost_usd": 3.75,
                "start_time": "2026-06-01 01:00:00",
                "end_time": "2026-06-01 01:30:00",
                "max_driver_cpu_usage": 20,
                "avg_driver_cpu_usage": 10,
                "max_driver_mem_usage": 20,
                "max_driver_mem_swap": 0,
                "driver_net_write": 1,
                "driver_net_read": 1,
                "driver_node_type": "Standard_D8ds_v5",
                "max_workers": 2,
                "avg_workers": 2,
                "max_cpu_usage": 30,
                "avg_cpu_usage": 15,
                "max_worker_mem_usage": 25,
                "max_worker_mem_swap": 0,
                "worker_net_write": 1,
                "worker_net_read": 1,
            }
        ],
    )

    with TestClient(app, base_url="http://127.0.0.1") as client:
        service = app.state.run_service
        alteryx_run = service.create_run(service.preview(alteryx_dir).snapshot_id)
        service.execute(alteryx_run.id)
        informatica_run = service.create_run(service.preview(informatica_dir).snapshot_id)
        service.execute(informatica_run.id)
        databricks_run = service.create_run(service.preview(databricks_dir).snapshot_id)
        service.execute(databricks_run.id)

        api_runs = {item["id"]: item for item in client.get("/api/runs").json()["runs"]}
        assert api_runs[alteryx_run.id]["assessment_type"] == "Alteryx"
        assert api_runs[informatica_run.id]["assessment_type"] == "Informatica"
        assert api_runs[databricks_run.id]["assessment_type"] == "Databricks"

        home = client.get("/")
        assert home.status_code == 200
        assert "<th>Assessment Type</th>" in home.text
        assert f"{alteryx_run.id[:8]} · Alteryx · completed" in home.text
        assert f"{informatica_run.id[:8]} · Informatica · completed" in home.text
        assert f"{databricks_run.id[:8]} · Databricks · completed" in home.text
        assert '<span class="badge">Alteryx</span>' in home.text
        assert '<span class="badge">Informatica</span>' in home.text
        assert '<span class="badge">Databricks</span>' in home.text

        portfolio = client.get(f"/ui/portfolio?run_id={informatica_run.id}")
        assert portfolio.status_code == 200
        assert f"<code>{informatica_run.id[:12]}</code> · Informatica" in portfolio.text
        assert f"{databricks_run.id[:8]} · Databricks · completed" in portfolio.text
        assert '<div class="kpi-label">Fabric Build Readiness</div>' in portfolio.text
        assert "1 / 1" in portfolio.text
        assert "(100%)" in portfolio.text
        assert "1 connection &amp; binding setup · 0 custom build" in portfolio.text


def test_portfolio_readiness_tile_covers_all_assessed_workflows_without_double_counting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ACCELERATOR_ARTIFACT_DIR", str(tmp_path / "artifacts"))

    estate = tmp_path / "mixed-alteryx"
    estate.mkdir()
    # 1. Clean native workflow (Dataflow Gen2, 0 unsupported tools)
    (estate / "01_clean.yxmd").write_text(
        """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2023.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput"/>
      <Properties><Configuration><File>in.csv</File></Configuration></Properties>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
      <Properties><Configuration><File>out.csv</File></Configuration></Properties>
    </Node>
  </Nodes>
  <Connections>
    <Connection>
      <Origin ToolID="1" Connection="Output"/>
      <Destination ToolID="2" Connection="Input"/>
    </Connection>
  </Connections>
</AlteryxDocument>""",
        encoding="utf-8",
    )
    # 2. Native route + 1 flagged tool (Summarize)
    (estate / "02_native_review.yxmd").write_text(
        """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2023.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput"/>
      <Properties><Configuration><File>in.csv</File></Configuration></Properties>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxSpatialPluginsGui.Summarize.Summarize"/>
      <Properties><Configuration/></Properties>
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
      <Properties><Configuration><File>out.csv</File></Configuration></Properties>
    </Node>
  </Nodes>
  <Connections>
    <Connection>
      <Origin ToolID="1" Connection="Output"/>
      <Destination ToolID="2" Connection="Input"/>
    </Connection>
    <Connection>
      <Origin ToolID="2" Connection="Output"/>
      <Destination ToolID="3" Connection="Input"/>
    </Connection>
  </Connections>
</AlteryxDocument>""",
        encoding="utf-8",
    )
    # 3. Custom build only (missing external macro + Download tool)
    (estate / "03_custom_only.yxmd").write_text(
        """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2023.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxConnectorGui.Download.Download"/>
      <Properties><Configuration/></Properties>
    </Node>
    <Node ToolID="2">
      <GuiSettings/>
      <Properties><Configuration/></Properties>
      <EngineSettings Macro="GreatArcs.yxmc"/>
    </Node>
  </Nodes>
  <Connections/>
</AlteryxDocument>""",
        encoding="utf-8",
    )

    with TestClient(app, base_url="http://127.0.0.1") as client:
        service = app.state.run_service
        run = service.create_run(service.preview(estate).snapshot_id)
        service.execute(run.id)

        portfolio = client.get(f"/ui/portfolio?run_id={run.id}")
        assert portfolio.status_code == 200
        assert '<div class="kpi-label">Fabric Build Readiness</div>' in portfolio.text
        assert "2 / 3" in portfolio.text
        assert "(67%)" in portfolio.text
        assert (
            "2 connection &amp; binding setup (1 with tool review)"
            " · 1 custom build (macro not available, Download)"
            in portfolio.text
        )
        assert "Manual Rework / Findings" not in portfolio.text

        offline = client.get(f"/api/runs/{run.id}/offline-dashboard")
        assert offline.status_code == 200
        with zipfile.ZipFile(io.BytesIO(offline.content)) as archive:
            offline_html = archive.read("index.html").decode()
        assert 'id="kpi-readiness"' in offline_html
        assert "Fabric build readiness" in offline_html
        assert "macro not available" in offline_html

        # Disabling Fabric Deployment tab must NOT mislabel Alteryx as Telemetry
        service.update_feature_flags(
            service.feature_flags().model_copy(update={"fabric_deployment": False})
        )
        portfolio_no_deploy = client.get(f"/ui/portfolio?run_id={run.id}")
        assert portfolio_no_deploy.status_code == 200
        assert "2 / 3" in portfolio_no_deploy.text
        assert "Telemetry" not in portfolio_no_deploy.text


def test_leadership_scorecard_and_connector_readiness_are_data_driven(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from accelerator.ui.readiness import classify_endpoint

    assert classify_endpoint("abfss://raw@acct.dfs.core.windows.net/sales") == (
        "Cloud Storage / OneLake"
    )
    assert classify_endpoint(r"\\sharepoint\Shared Documents\Orders.xlsx") == (
        "SharePoint / Web / API"
    )
    assert classify_endpoint("odbc:Driver={SQL Server};Server=prod-sql;Database=dw;") == (
        "Relational / Enterprise DB"
    )
    assert classify_endpoint(r".\Sources\src_Current.xlsx|||`Sheet1$`") == (
        "Local / File Share"
    )
    assert classify_endpoint("STG_LEDGER_CONTENT") == "Named Dataset / Table"

    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ACCELERATOR_ARTIFACT_DIR", str(tmp_path / "artifacts"))

    estate = tmp_path / "coupled-alteryx"
    estate.mkdir()
    shared_sp = r"\\sharepoint\Shared Documents\Orders.xlsx"
    # Wave 1 workflow reading shared SharePoint file + writing local CSV
    (estate / "01_wave1.yxmd").write_text(
        f"""<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2023.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput"/>
      <Properties><Configuration><File>{shared_sp}|||`Sheet1$`</File></Configuration></Properties>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
      <Properties><Configuration><File>C:\\exports\\orders_clean.csv</File></Configuration></Properties>
    </Node>
  </Nodes>
  <Connections>
    <Connection>
      <Origin ToolID="1" Connection="Output"/>
      <Destination ToolID="2" Connection="Input"/>
    </Connection>
  </Connections>
</AlteryxDocument>""",
        encoding="utf-8",
    )
    odbc_conn = "odbc:Driver={SQL Server};Server=prod-sql;"
    # Wave 2 workflow (Summarize tool) reading the SAME shared SharePoint file (cross-wave!)
    (estate / "02_wave2.yxmd").write_text(
        f"""<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2023.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput"/>
      <Properties><Configuration><File>{shared_sp}|||`Sheet2$`</File></Configuration></Properties>
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="AlteryxSpatialPluginsGui.Summarize.Summarize"/>
      <Properties><Configuration/></Properties>
    </Node>
    <Node ToolID="3">
      <GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
      <Properties><Configuration><File>{odbc_conn}</File></Configuration></Properties>
    </Node>
  </Nodes>
  <Connections>
    <Connection>
      <Origin ToolID="1" Connection="Output"/>
      <Destination ToolID="2" Connection="Input"/>
    </Connection>
    <Connection>
      <Origin ToolID="2" Connection="Output"/>
      <Destination ToolID="3" Connection="Input"/>
    </Connection>
  </Connections>
</AlteryxDocument>""",
        encoding="utf-8",
    )

    with TestClient(app, base_url="http://127.0.0.1") as client:
        service = app.state.run_service
        snap = service.preview(estate)
        # Assign business owners to 100% of workflows -> Business ownership must become Green!
        owners = {item.display_path: "Alice" for item in snap.workflows}
        run = service.create_run(snap.snapshot_id, {}, owners)
        service.execute(run.id)

        portfolio = client.get(f"/ui/portfolio?run_id={run.id}")
        assert portfolio.status_code == 200
        assert "All 2 workflow(s) have an assigned business owner" in portfolio.text
        assert "Connector &amp; Network Readiness" in portfolio.text
        assert "SharePoint / Web / API" in portfolio.text
        assert "Local / File Share" in portfolio.text
        assert "Relational / Enterprise DB" in portfolio.text
        assert "Shared Endpoints &amp; Cross-Wave Coupling" in portfolio.text
        assert "Wave 1, Wave 2 · Cross-wave" in portfolio.text
        assert "Balanced · " in portfolio.text

        capacity_page = client.get(f"/ui/capacity?run_id={run.id}")
        assert capacity_page.status_code == 200
        assert "Projected F-SKU (Balanced): F4" in capacity_page.text
        assert '<div class="kpi-value">F4</div>' in portfolio.text

        offline = client.get(f"/api/runs/{run.id}/offline-dashboard")
        assert offline.status_code == 200
        with zipfile.ZipFile(io.BytesIO(offline.content)) as archive:
            off_html = archive.read("index.html").decode()
        assert "Connector &amp; network readiness" in off_html
        assert "Shared endpoints &amp; cross-wave coupling" in off_html
        assert 'id="scorecard-connector"' in off_html
        assert 'id="assessment-type"' in off_html
        assert 'id="decision-funding-boundary"' in off_html
        assert 'id="overview-priorities"' in off_html
        assert 'id="overview-wave-rows"' in off_html
        assert 'id="overview-capacity-card"' in off_html
        assert 'id="overview-confidence-list"' in off_html
        assert 'id="attention-only-filter"' in off_html
        assert "Wave exit gates &amp; governance criteria" in off_html
        assert "Insights &amp; Risks" not in off_html
        assert "Balanced scenario" in off_html


def test_ui_generate_recommended_code_persists_to_generated_fabric_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    artifact_dir = tmp_path / "generated-fabric-workflows"
    monkeypatch.setenv("ACCELERATOR_STATE_DIR", str(state_dir))
    monkeypatch.setenv("ACCELERATOR_ARTIFACT_DIR", str(artifact_dir))
    monkeypatch.delenv("ACCELERATOR_WEB_ROOT", raising=False)

    workflow_dir = tmp_path / "workflows"
    workflow_dir.mkdir()
    (workflow_dir / "clean_orders.yxmd").write_text(
        """<AlteryxDocument><Nodes>
<Node ToolID="1">
  <GuiSettings Plugin="AlteryxBasePluginsGui.InputData.InputData"/>
  <Properties><Configuration><File>orders.csv</File></Configuration></Properties>
</Node>
<Node ToolID="2">
  <GuiSettings Plugin="AlteryxBasePluginsGui.Filter.Filter"/>
  <Properties><Configuration><Expression>[Amount] &gt; 0</Expression></Configuration></Properties>
</Node>
<Node ToolID="3">
  <GuiSettings Plugin="AlteryxBasePluginsGui.OutputData.OutputData"/>
  <Properties><Configuration><File>clean_orders.csv</File></Configuration></Properties>
</Node>
</Nodes><Connections>
<Connection>
  <Origin ToolID="1" Connection="Output"/>
  <Destination ToolID="2" Connection="Input"/>
</Connection>
<Connection>
  <Origin ToolID="2" Connection="True"/>
  <Destination ToolID="3" Connection="Input"/>
</Connection>
</Connections></AlteryxDocument>""",
        encoding="utf-8",
    )

    with TestClient(app, base_url="http://localhost") as client:
        service = app.state.run_service
        run = service.create_run(service.preview(workflow_dir).snapshot_id)
        service.execute(run.id)
        headers = {"origin": "http://localhost", "x-accelerator-token": app.state.csrf_token}

        deploy_page = client.get(f"/ui/deployment?run_id={run.id}")
        assert deploy_page.status_code == 200
        assert str(artifact_dir) in deploy_page.text

        # 1. Override: generate Notebook writes notebook files to artifact_dir
        override = client.post(
            "/ui/deployment/preview",
            data={"run_id": run.id, "target": "notebook"},
            headers=headers,
        )
        assert override.status_code == 200
        wf_folder = artifact_dir / "clean_orders"
        assert (wf_folder / "notebook-create-item.json").is_file()
        assert (wf_folder / "notebook-content.ipynb").is_file()

        # 2. Generate Recommended Code writes Dataflow Gen2 and cleans unselected Notebook override
        rec = client.post(
            "/ui/deployment/preview",
            data={"run_id": run.id, "target": "recommended"},
            headers=headers,
        )
        assert rec.status_code == 200
        assert f"Saved to <code>{artifact_dir.resolve()}</code>" in rec.text
        assert (wf_folder / "dataflow-create-item.json").is_file()
        assert (wf_folder / "dataflow-mashup.pq").is_file()
        assert (wf_folder / "README.md").is_file()
        assert not (wf_folder / "notebook-create-item.json").exists()
        assert (artifact_dir / "latest.json").is_file()
        assert (artifact_dir / "artifact-index.json").is_file()
        assert (artifact_dir / "deployment-plan.json").is_file()
        assert (artifact_dir / "DEPLOYMENT.txt").is_file()
        latest = json.loads((artifact_dir / "latest.json").read_text(encoding="utf-8"))
        assert latest["run_id"] == run.id
        assert "dataflow" in latest["targets"]
        assert "notebook" not in latest["targets"]

        # 3. In server mode (allow_local_filesystem=false), preview does not write to disk
        server_artifacts = tmp_path / "server-artifacts"
        monkeypatch.setenv("ACCELERATOR_MODE", "server")
        monkeypatch.setenv("ACCELERATOR_API_TOKEN", "server-secret-token")
        monkeypatch.setenv("ACCELERATOR_ARTIFACT_DIR", str(server_artifacts))
        service.artifact_root = server_artifacts
        server_preview = client.post(
            "/ui/deployment/preview",
            data={"run_id": run.id, "target": "recommended"},
            headers={**headers, "authorization": "Bearer server-secret-token"},
        )
        assert server_preview.status_code == 200
        assert "Saved to" not in server_preview.text
        assert not server_artifacts.exists()





