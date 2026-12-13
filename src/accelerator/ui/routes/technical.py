"""Technical detail pages: workflow drawer and technical registers."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from accelerator.ui.dependencies import UIDependencies
from accelerator.ui.graph_svg import compute_graph_shape, render_workflow_svg, support_metadata
from accelerator.ui.templating import templates
from accelerator.ui.viewmodels import resolve_active_run, review_priority, tool_mapping_bars
from etl_portfolio_assessment.evidence.extractor import EvidenceResponse, WorkflowEvidence


def register(router: APIRouter, deps: UIDependencies) -> None:
    """Add the technical detail pages to ``router``."""

    @router.get(
        "/ui/runs/{identity}/workflows/{workflow_index}/drawer",
        response_class=HTMLResponse,
    )
    def ui_workflow_drawer(
        request: Request,
        identity: str,
        workflow_index: int,
        tab: Annotated[
            Literal["summary", "source", "fabric", "risk", "validation", "deployment"],
            Query(),
        ] = "summary",
    ) -> HTMLResponse:
        service = deps.get_run_service()
        missing = "Completed assessment run not found"
        run = deps.lookup_run(service.get_run, identity, detail=missing)
        if run.result is None:
            raise HTTPException(status_code=404, detail=missing)
        if workflow_index < 0 or workflow_index >= len(run.result.assessments):
            raise HTTPException(status_code=404, detail="Workflow index out of range")
        wf = run.result.assessments[workflow_index]
        feature_flags = service.feature_flags()
        technical_details_supported = (
            feature_flags.technical_details
            and service.supports_technical_details(identity)
        )
        generation_supported = service.supports_generation(identity)
        deployment_supported = (
            feature_flags.fabric_deployment and generation_supported
        )
        source_design = service.source_fabric_design(identity, workflow_index)
        drawer_tabs = [("summary", "Summary")]
        if technical_details_supported:
            drawer_tabs.append(("source", "Source Workflow"))
        if generation_supported or source_design is not None:
            drawer_tabs.append(("fabric", "Fabric Design"))
        drawer_tabs.extend(
            [
                ("risk", "Risk Assessment"),
                ("validation", "Validation"),
            ]
        )
        if deployment_supported:
            drawer_tabs.append(("deployment", "Fabric Deployment"))
        allowed_tabs = {key for key, _label in drawer_tabs}
        if tab not in allowed_tabs:
            tab = "summary"
        evidence: WorkflowEvidence | None = None
        svg_markup = ""
        if technical_details_supported and tab in {"source", "risk"}:
            try:
                ev_response = service.evidence(identity, workflow_index)
                if ev_response.workflows:
                    evidence = ev_response.workflows[0]
                    if tab == "source":
                        svg_markup = render_workflow_svg(evidence)
            except (KeyError, OSError, ValueError):
                evidence = None
                svg_markup = '<div class="empty-inline">Workflow graph evidence unavailable.</div>'
        shape = compute_graph_shape(evidence)
        executable_stages: list[dict[str, str]] = []
        if evidence is not None:
            for node in evidence.nodes:
                if (
                    node.disabled
                    or node.support == "neutral"
                    or "container" in node.name.casefold()
                ):
                    continue
                target_lbl, _ = support_metadata(node.support)
                executable_stages.append(
                    {
                        "id": node.id,
                        "name": node.name,
                        "support": node.support,
                        "target": target_lbl,
                    }
                )
        mapping_bars = tool_mapping_bars([wf])
        design_mappings = [
            {
                "name": t.name,
                "count": t.count,
                "support": t.support,
                "target": support_metadata(t.support)[0],
                "mapping": support_metadata(t.support)[1],
            }
            for t in wf.tools
        ]
        risk = {
            "performance": review_priority(max(wf.tool_count, shape.depth), 20, 50),
            "operational": review_priority(
                len(wf.dependencies) + shape.branches + shape.containers, 1, 8
            ),
            "compatibility": review_priority(len(wf.unsupported_tools), 1, 5),
        }
        return templates.TemplateResponse(
            request,
            "partials/workflow_drawer.html",
            {
                "run": run,
                "wf": wf,
                "workflow_index": workflow_index,
                "tab": tab,
                "drawer_tabs": drawer_tabs,
                "source_design": source_design,
                "evidence": evidence,
                "svg_markup": svg_markup,
                "shape": shape,
                "executable_stages": executable_stages,
                "mapping_bars": mapping_bars,
                "design_mappings": design_mappings,
                "risk": risk,
                "feature_flags": feature_flags,
            },
        )

    @router.get("/ui/technical", response_class=HTMLResponse)
    def ui_technical(
        request: Request,
        run_id: str | None = None,
        register: Annotated[
            Literal["tools", "expressions", "endpoints", "dependencies", "findings", "connections"],
            Query(),
        ] = "tools",
        q: str = "",
        workflow: str = "",
        page: Annotated[int, Query(ge=0)] = 0,
    ) -> HTMLResponse:
        deps.require_feature("technical_details")
        service = deps.get_run_service()
        run = resolve_active_run(service, run_id)
        if (
            run
            and run.status == "completed"
            and not service.supports_technical_details(run.id)
        ):
            return templates.TemplateResponse(
                request,
                "partials/technical_unavailable.html",
                {"run": run},
            )
        assessments = run.result.assessments if (run and run.result) else []
        workflow_names = [a.path for a in assessments]
        tech_kpis = {
            "workflows": len(assessments),
            "tools": sum(a.tool_count for a in assessments),
            "connections": sum(a.connection_count for a in assessments),
            "dependencies": sum(len(a.dependencies) for a in assessments),
            "endpoints": sum(len(a.data_sources) for a in assessments),
            "findings": (run.result.failed_count if (run and run.result) else 0)
            + sum(len(a.unsupported_tools) for a in assessments),
        }
        mapping_bars = tool_mapping_bars(assessments)

        ev_data: EvidenceResponse | None = None
        if run and run.status == "completed" and register in {
            "tools",
            "expressions",
            "findings",
            "connections",
        }:
            try:
                ev_data = service.evidence(run.id, None)
            except (KeyError, OSError, ValueError):
                ev_data = None

        columns: list[str]
        all_rows: list[list[str]] = []
        if register == "tools":
            columns = ["Workflow", "Tool ID", "Tool", "Mapping", "Fabric Target", "Disabled"]
            if ev_data:
                for ev_wf in ev_data.workflows:
                    for node in ev_wf.nodes:
                        target_lbl, map_lbl = support_metadata(node.support)
                        all_rows.append(
                            [
                                ev_wf.workflow_path,
                                node.id,
                                node.name,
                                map_lbl,
                                target_lbl,
                                "Yes" if node.disabled else "No",
                            ]
                        )
            else:
                for wf in assessments:
                    for t in wf.tools:
                        target_lbl, map_lbl = support_metadata(t.support)
                        all_rows.append(
                            [wf.path, "—", f"{t.name} (x{t.count})", map_lbl, target_lbl, "No"]
                        )
        elif register == "expressions":
            columns = ["Workflow", "Tool ID", "Tool", "Source Expression", "Mapping Guidance"]
            if ev_data:
                for ev_wf in ev_data.workflows:
                    for node in ev_wf.nodes:
                        _, map_lbl = support_metadata(node.support)
                        for expr in node.expressions:
                            all_rows.append(
                                [ev_wf.workflow_path, node.id, node.name, expr, map_lbl]
                            )
        elif register == "endpoints":
            columns = ["Workflow", "Direction", "Platform", "Location"]
            for wf in assessments:
                for ep in wf.data_sources:
                    all_rows.append([wf.path, "Referenced endpoint", wf.source_product, ep])
        elif register == "dependencies":
            columns = ["Workflow", "Type", "Reference"]
            for wf in assessments:
                for dep in wf.dependencies:
                    dep_type = (
                        "Macro reference" if dep.lower().endswith(".yxmc") else "Dependency"
                    )
                    all_rows.append([wf.path, dep_type, dep])
        elif register == "findings":
            columns = ["Workflow", "Tool / Source", "Severity", "Evidence / Action"]
            if run and run.result:
                for failure in run.result.failures:
                    all_rows.append(["Parse failure", "Parser", "High", failure])
            for wf in assessments:
                for u in wf.unsupported_tools:
                    tool_label = u.strip() or "Unrecognized / macro node"
                    all_rows.append(
                        [
                            wf.path,
                            tool_label,
                            "High",
                            f"{tool_label}: requires tool review or custom build",
                        ]
                    )
            if ev_data:
                for ev_wf in ev_data.workflows:
                    for finding in ev_wf.findings:
                        all_rows.append([ev_wf.workflow_path, "Workflow", "Medium", finding])
        else:
            columns = ["Workflow", "From Tool", "From Anchor", "To Tool", "To Anchor"]
            if ev_data:
                for ev_wf in ev_data.workflows:
                    for edge in ev_wf.edges:
                        all_rows.append(
                            [
                                ev_wf.workflow_path,
                                edge.source,
                                edge.source_anchor,
                                edge.target,
                                edge.target_anchor,
                            ]
                        )

        query = q.strip().casefold()
        wf_filter = workflow.strip()
        filtered_rows = [
            row
            for row in all_rows
            if (not wf_filter or row[0] == wf_filter)
            and (not query or query in " ".join(row).casefold())
        ]
        page_size = 50
        total_rows = len(filtered_rows)
        total_pages = max(1, (total_rows + page_size - 1) // page_size)
        safe_page = min(page, total_pages - 1)
        start = safe_page * page_size
        return templates.TemplateResponse(
            request,
            "partials/technical.html",
            {
                "run": run,
                "register": register,
                "q": q,
                "workflow_filter": wf_filter,
                "workflow_names": workflow_names,
                "tech_kpis": tech_kpis,
                "mapping_bars": mapping_bars,
                "columns": columns,
                "rows": filtered_rows[start : start + page_size],
                "total_rows": total_rows,
                "page": safe_page,
                "total_pages": total_pages,
            },
        )
