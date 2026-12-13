"""Intake pages: local folder, browser upload, and SharePoint folder previews."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from accelerator.intake.sharepoint import SharePointIntakeError, stage_sharepoint_folder
from accelerator.intake.uploads import stage_uploads
from accelerator.runtime.models import SnapshotPreview, WorkflowAssignment
from accelerator.runtime.runs import RunService
from accelerator.settings import Settings, public_error_detail
from accelerator.ui.dependencies import UIDependencies, logger
from accelerator.ui.templating import templates
from accelerator.ui.viewmodels import intake_source_context, recent_runs, validate_source_family
from etl_migration_core.intake.archive import InputRejectedError


def _uploaded_preview_target(staged: list[Path], directory: Path) -> Path:
    if len(staged) == 1 and staged[0].suffix.lower() in {".zip", ".yxzp"}:
        return staged[0]
    return directory


def render_intake(
    request: Request,
    service: RunService,
    *,
    source_family: str = "alteryx",
    snapshot: SnapshotPreview | None = None,
    assignment_items: list[WorkflowAssignment] | None = None,
    error: str | None = None,
    local_path: str = "",
    sharepoint_url: str = "",
    intake_method: Literal["files", "sharepoint"] = "files",
) -> HTMLResponse:
    settings = Settings.from_environment()
    return templates.TemplateResponse(
        request,
        "partials/intake.html",
        {
            "allow_local_filesystem": settings.allow_local_filesystem,
            "runs": recent_runs(service),
            "snapshot": snapshot,
            "assignment_items": assignment_items or [],
            "error": error,
            "local_path": local_path,
            "sharepoint_url": sharepoint_url,
            "intake_method": intake_method,
            **intake_source_context(service, source_family),
        },
    )


def register(router: APIRouter, deps: UIDependencies) -> None:
    """Add the intake pages to ``router``."""

    @router.get("/ui/intake", response_class=HTMLResponse)
    def ui_intake(request: Request) -> HTMLResponse:
        return render_intake(request, deps.get_run_service())

    @router.post("/ui/intake/local", response_class=HTMLResponse)
    def ui_intake_local(
        request: Request,
        path: Annotated[str, Form()],
        source_family: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        settings = Settings.from_environment()
        service = deps.get_run_service()
        error: str | None = None
        snapshot: SnapshotPreview | None = None
        assignment_items: list[WorkflowAssignment] = []
        cleaned = path.strip()
        if not settings.allow_local_filesystem:
            error = "Local filesystem access is disabled in server mode."
        elif cleaned.startswith(("\\\\", "//")):
            error = "UNC paths are not accepted."
        else:
            try:
                snapshot = service.preview(Path(cleaned))
                validate_source_family(snapshot, source_family, service)
                assignment_items = service.assignment_items(snapshot.snapshot_id)
            except (InputRejectedError, ValueError, OSError) as exc:
                snapshot = None
                assignment_items = []
                error = public_error_detail(exc, logger)
        return render_intake(
            request,
            service,
            source_family=source_family,
            snapshot=snapshot,
            assignment_items=assignment_items,
            error=error,
            local_path=cleaned,
        )

    @router.post("/ui/intake/upload", response_class=HTMLResponse)
    async def ui_intake_upload(
        request: Request,
        files: Annotated[list[UploadFile], File()],
        source_family: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        service = deps.get_run_service()
        error: str | None = None
        snapshot: SnapshotPreview | None = None
        assignment_items: list[WorkflowAssignment] = []
        try:
            with tempfile.TemporaryDirectory(prefix="accelerator-ui-upload-") as directory:
                sandbox = Path(directory)
                staged = await stage_uploads(files, sandbox)
                preview_target = _uploaded_preview_target(staged, sandbox)
                snapshot = await run_in_threadpool(service.preview, preview_target)
                validate_source_family(snapshot, source_family, service)
                assignment_items = await run_in_threadpool(
                    service.assignment_items, snapshot.snapshot_id
                )
        except (HTTPException, InputRejectedError, ValueError, OSError) as exc:
            snapshot = None
            assignment_items = []
            error = (
                str(exc.detail)
                if isinstance(exc, HTTPException)
                else public_error_detail(exc, logger)
            )
        return render_intake(
            request,
            service,
            source_family=source_family,
            snapshot=snapshot,
            assignment_items=assignment_items,
            error=error,
        )

    @router.post("/ui/intake/sharepoint", response_class=HTMLResponse)
    async def ui_intake_sharepoint(
        request: Request,
        folder_url: Annotated[str, Form()],
        source_family: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        deps.require_feature("sharepoint_folder_intake")
        service = deps.get_run_service()
        error: str | None = None
        snapshot: SnapshotPreview | None = None
        assignment_items: list[WorkflowAssignment] = []
        cleaned_url = folder_url.strip()
        try:
            with tempfile.TemporaryDirectory(prefix="accelerator-ui-sharepoint-") as directory:
                sandbox = Path(directory)
                staged = await run_in_threadpool(
                    stage_sharepoint_folder, cleaned_url, sandbox
                )
                preview_target = _uploaded_preview_target(staged, sandbox)
                snapshot = await run_in_threadpool(service.preview, preview_target)
                validate_source_family(snapshot, source_family, service)
                assignment_items = await run_in_threadpool(
                    service.assignment_items, snapshot.snapshot_id
                )
        except (InputRejectedError, SharePointIntakeError, ValueError, OSError) as exc:
            snapshot = None
            assignment_items = []
            error = public_error_detail(exc, logger)
        return render_intake(
            request,
            service,
            source_family=source_family,
            snapshot=snapshot,
            assignment_items=assignment_items,
            error=error,
            sharepoint_url=cleaned_url,
            intake_method="sharepoint",
        )
