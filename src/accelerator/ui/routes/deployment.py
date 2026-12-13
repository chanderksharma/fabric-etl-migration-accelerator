"""Fabric deployment pages: candidate preview, dry run, and CI/CD dispatch."""

from __future__ import annotations

import json
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from accelerator.delivery.base import DeploymentTarget
from accelerator.delivery.github import GitHubDeploymentSelection
from accelerator.delivery.gitlab import GitLabDeploymentSelection
from accelerator.settings import Settings, public_error_detail
from accelerator.ui.dependencies import UIDependencies, logger
from accelerator.ui.templating import templates
from accelerator.ui.viewmodels import (
    deployment_counts,
    recommended_deployment_target,
    recommended_targets_for,
    resolve_active_run,
)
from etl_target_fabric.compilers.alteryx import Candidate, Target
from etl_target_fabric.delivery.deployer import dry_run

_FABRIC_TARGETS: tuple[Target, ...] = ("dataflow", "notebook", "pipeline")


def register(router: APIRouter, deps: UIDependencies) -> None:
    """Add the deployment pages to ``router``."""

    @router.get("/ui/deployment", response_class=HTMLResponse)
    def ui_deployment(
        request: Request,
        run_id: str | None = None,
        workflow: str = "",
    ) -> HTMLResponse:
        deps.require_feature("fabric_deployment")
        service = deps.get_run_service()
        run = resolve_active_run(service, run_id)
        generation_supported = (
            service.supports_generation(run.id)
            if run and run.status == "completed"
            else False
        )
        if (
            generation_supported
            and run
            and run.status == "completed"
            and run.routing_basis != "compiler_confirmed"
        ):
            try:
                service.ensure_fabric_fit(run.id)
                refreshed = service.get_run(run.id)
                if refreshed is not None:
                    run = refreshed
            except (KeyError, OSError, ValueError):
                pass
        targets = deps.get_target_registry().list_providers()
        assessments = run.result.assessments if (run and run.result) else []
        selected_wf = next((wf for wf in assessments if wf.path == workflow), None)
        dep_counts = deployment_counts(assessments)
        settings = Settings.from_environment()
        return templates.TemplateResponse(
            request,
            "partials/deployment.html",
            {
                "run": run,
                "targets": targets,
                "selected_workflow": workflow,
                "selected_wf": selected_wf,
                "dep_counts": dep_counts,
                "generation_supported": generation_supported,
                "allow_local_filesystem": settings.allow_local_filesystem,
                "artifact_dir": str(service.artifact_root),
                "feature_flags": service.feature_flags(),
            },
        )

    @router.post("/ui/deployment/preview", response_class=HTMLResponse)
    def ui_deployment_preview(
        request: Request,
        run_id: Annotated[str, Form()],
        target: Annotated[str, Form()] = "recommended",
        workflow: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        deps.require_feature("fabric_deployment")
        service = deps.get_run_service()
        settings = Settings.from_environment()
        error: str | None = None
        candidates: list[Candidate] = []
        saved_root: str | None = None
        chosen = target if target in (*_FABRIC_TARGETS, "recommended", "all") else "recommended"
        try:
            run = service.get_run(run_id)
            assessments = run.result.assessments if (run and run.result) else []
            scoped = [wf for wf in assessments if not workflow or wf.path == workflow]
            targets_by_workflow: dict[str, list[Target]] = {}
            for wf in scoped:
                if chosen == "recommended":
                    targets_by_workflow[wf.path] = list(recommended_targets_for(wf))
                elif chosen == "all":
                    targets_by_workflow[wf.path] = list(_FABRIC_TARGETS)
                else:
                    targets_by_workflow[wf.path] = [cast(Target, chosen)]

            if settings.allow_local_filesystem:
                persisted = service.write_selected_artifacts(
                    run_id,
                    targets_by_workflow,
                    write_plan=chosen in {"recommended", "all"},
                    clean_unselected_targets=chosen == "recommended",
                )
                candidates = persisted.candidates
                saved_root = str(persisted.root)
            else:
                needed_targets = list(
                    dict.fromkeys(
                        t for selected in targets_by_workflow.values() for t in selected
                    )
                )
                by_target = {t: service.preview_candidates(run_id, t) for t in needed_targets}
                for wf_path, selected in targets_by_workflow.items():
                    for t in selected:
                        candidates.extend(
                            c for c in by_target.get(t, []) if c.workflow == wf_path
                        )
        except (KeyError, OSError, ValueError) as exc:
            error = public_error_detail(exc, logger)
        return templates.TemplateResponse(
            request,
            "partials/deployment_preview.html",
            {
                "candidates": candidates,
                "target": chosen,
                "saved_root": saved_root,
                "artifact_dir": str(service.artifact_root),
                "error": error,
            },
        )

    @router.post("/ui/deployment/dry-run", response_class=HTMLResponse)
    def ui_deployment_dry_run(
        request: Request,
        run_id: Annotated[str, Form()],
        workspace_id: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        deps.require_feature("fabric_deployment")
        service = deps.get_run_service()
        try:
            if not service.supports_generation(run_id):
                raise ValueError(
                    "This source plugin does not support Fabric code generation"
                )
            candidates = [
                c
                for t in _FABRIC_TARGETS
                for c in service.preview_candidates(run_id, t)
            ]
            result = dry_run(
                candidates,
                approved_workspace=Settings.from_environment().dev_workspace_id,
                requested_workspace=workspace_id.strip() or "dev",
            )
            return templates.TemplateResponse(
                request,
                "partials/deployment_result.html",
                {
                    "error": None,
                    "title": "Dry-Run Validation Result",
                    "status": "allowed" if result.allowed else "blocked",
                    "ok": result.allowed,
                    "message": (
                        f"Planned mutations: {len(result.planned_mutations)} · "
                        f"Blockers: {len(result.blockers)}"
                    ),
                    "details": json.dumps(result.model_dump(mode="json"), indent=2),
                },
            )
        except (KeyError, OSError, ValueError) as exc:
            return templates.TemplateResponse(
                request,
                "partials/deployment_result.html",
                {"error": public_error_detail(exc, logger)},
            )

    @router.post("/ui/deployment/dispatch", response_class=HTMLResponse)
    def ui_deployment_dispatch(
        request: Request,
        run_id: Annotated[str, Form()],
        provider: Annotated[Literal["github", "gitlab"], Form()],
        repository: Annotated[str, Form()],
        source_workflow: Annotated[str, Form()],
        target: Annotated[
            Literal["recommended", "notebook", "dataflow", "pipeline", "bundle"], Form()
        ] = "recommended",
        ref: Annotated[str, Form()] = "main",
    ) -> HTMLResponse:
        deps.require_feature("fabric_deployment")
        try:
            service = deps.get_run_service()
            if not service.supports_generation(run_id):
                raise ValueError(
                    "This source plugin does not support Fabric code generation"
                )
            resolved_target: DeploymentTarget
            if target == "recommended":
                run = service.get_run(run_id)
                assessments = run.result.assessments if (run and run.result) else []
                matched = next(
                    (wf for wf in assessments if wf.path == source_workflow.strip()), None
                )
                resolved_target = (
                    recommended_deployment_target(matched) if matched is not None else "notebook"
                )
            else:
                resolved_target = target
            if provider == "github":
                gh_res = deps.dispatch_github(
                    run_id,
                    GitHubDeploymentSelection(
                        repository_url=repository.strip(),
                        source_workflow=source_workflow.strip(),
                        target=resolved_target,
                        ref=ref.strip() or None,
                    ),
                )
                payload = gh_res.model_dump(mode="json")
                title = "GitHub Actions Dispatch"
            else:
                gl_res = deps.dispatch_gitlab(
                    run_id,
                    GitLabDeploymentSelection(
                        project_url=repository.strip(),
                        source_workflow=source_workflow.strip(),
                        target=resolved_target,
                        ref=ref.strip() or None,
                    ),
                )
                payload = gl_res.model_dump(mode="json")
                title = "GitLab CI Dispatch"
            return templates.TemplateResponse(
                request,
                "partials/deployment_result.html",
                {
                    "error": None,
                    "title": title,
                    "status": "dispatched",
                    "ok": True,
                    "message": "Workflow dispatch accepted.",
                    "details": json.dumps(payload, indent=2),
                },
            )
        except (HTTPException, KeyError, OSError, ValueError) as exc:
            detail = (
                str(exc.detail)
                if isinstance(exc, HTTPException)
                else public_error_detail(exc, logger)
            )
            return templates.TemplateResponse(
                request,
                "partials/deployment_result.html",
                {"error": detail},
            )
