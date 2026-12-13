"""Pre-run intake: local and uploaded previews, snapshots, and the native folder picker."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from starlette.concurrency import run_in_threadpool

from accelerator.intake.uploads import BoundedUploadRoute, stage_uploads
from accelerator.runtime.limits import InsufficientStorageError
from accelerator.runtime.models import SnapshotPreview
from accelerator.server.dependencies import (
    limit_http_error,
    logger,
    require_free_space,
    require_local_filesystem,
    run_service,
)
from accelerator.server.schemas import FolderSelectionResponse, LocalSelection
from accelerator.settings import public_error_detail
from etl_migration_core.intake.discovery import InputRejectedError
from etl_target_fabric.application import FabricAssessmentApplication as AssessmentApplication
from etl_target_fabric.assessment.schemas import DiscoverySummaryResponse, EstateAssessmentResponse

router = APIRouter(route_class=BoundedUploadRoute)
application = AssessmentApplication()
_DIALOG_EXECUTOR: ThreadPoolExecutor | None = None


@router.get("/api/intake/preview", response_model=DiscoverySummaryResponse)
def preview(path: str = Query(min_length=1)) -> DiscoverySummaryResponse:
    """Preview a local file, ZIP, or folder before assessment."""
    require_local_filesystem()
    try:
        return application.preview(Path(path))
    except InputRejectedError as error:
        raise HTTPException(
            status_code=400,
            detail={"path": error.path, "reason": error.reason, "message": error.detail},
        ) from error


@router.post("/api/intake/upload", response_model=DiscoverySummaryResponse)
async def upload_preview(
    mode: Annotated[Literal["files", "zip", "folder"], Form()],
    files: Annotated[list[UploadFile], File()],
) -> DiscoverySummaryResponse:
    """Stage browser uploads locally and return the secure pre-run summary."""
    if mode == "zip" and len(files) != 1:
        raise HTTPException(status_code=400, detail="ZIP mode requires exactly one archive")
    require_free_space(Path(tempfile.gettempdir()), "stage uploaded files")

    sandbox = Path(tempfile.mkdtemp(prefix="alteryx-upload-"))
    try:
        staged = await stage_uploads(files, sandbox)
        target_path = staged[0] if mode == "zip" else sandbox
        return await run_in_threadpool(application.preview, target_path)
    except InputRejectedError as error:
        raise HTTPException(
            status_code=400,
            detail={"path": error.path, "reason": error.reason, "message": error.detail},
        ) from error
    finally:
        shutil.rmtree(sandbox, ignore_errors=False)


@router.post("/api/assessment/upload", response_model=EstateAssessmentResponse)
async def upload_assessment(
    mode: Annotated[Literal["files", "folder", "zip"], Form()],
    files: Annotated[list[UploadFile], File()],
) -> EstateAssessmentResponse:
    """Assess uploaded XML workflows with per-file fault isolation."""
    require_free_space(Path(tempfile.gettempdir()), "stage uploaded files")
    sandbox = Path(tempfile.mkdtemp(prefix="alteryx-assess-"))
    try:
        if mode == "zip" and len(files) != 1:
            raise HTTPException(status_code=400, detail="ZIP mode requires exactly one archive")
        staged = await stage_uploads(files, sandbox)
        return await run_in_threadpool(application.assess, staged[0] if mode == "zip" else sandbox)
    except InputRejectedError as error:
        raise HTTPException(status_code=400, detail=error.detail) from error
    finally:
        shutil.rmtree(sandbox, ignore_errors=False)


def _dialog_executor() -> ThreadPoolExecutor:
    global _DIALOG_EXECUTOR
    if _DIALOG_EXECUTOR is None:
        _DIALOG_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="folder-dialog")
    return _DIALOG_EXECUTOR


def shutdown_dialog_executor() -> None:
    global _DIALOG_EXECUTOR
    executor = _DIALOG_EXECUTOR
    _DIALOG_EXECUTOR = None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


def _pick_local_folder() -> str | None:
    import tkinter as tk
    from tkinter import filedialog

    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise RuntimeError("Native folder picker is unavailable") from error
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        root.lift()
        root.focus_force()
        selected = filedialog.askdirectory(
            parent=root,
            title="Select workflow folder",
            mustexist=True,
        )
    except tk.TclError as error:
        raise RuntimeError("Native folder picker is unavailable") from error
    finally:
        root.destroy()
    return selected or None


@router.post("/api/snapshots/browse-folder", response_model=FolderSelectionResponse)
async def browse_local_folder() -> FolderSelectionResponse:
    require_local_filesystem()
    try:
        loop = asyncio.get_running_loop()
        selected = await loop.run_in_executor(_dialog_executor(), _pick_local_folder)
    except (ImportError, RuntimeError, OSError) as error:
        raise HTTPException(
            status_code=501,
            detail="Native folder picker is unavailable in this environment",
        ) from error
    return FolderSelectionResponse(path=selected)


@router.post("/api/snapshots/local", response_model=SnapshotPreview)
def local_snapshot(selection: LocalSelection) -> SnapshotPreview:
    require_local_filesystem()
    if selection.path.startswith(("\\\\", "//")):
        raise HTTPException(status_code=400, detail="UNC paths are not accepted")
    try:
        return run_service().preview(Path(selection.path))
    except InsufficientStorageError as error:
        raise limit_http_error(error) from error
    except (InputRejectedError, ValueError, OSError) as error:
        raise HTTPException(status_code=400, detail=public_error_detail(error, logger)) from error


@router.post("/api/snapshots/upload", response_model=SnapshotPreview)
async def uploaded_snapshot(
    mode: Annotated[Literal["files", "zip", "folder"], Form()],
    files: Annotated[list[UploadFile], File()],
) -> SnapshotPreview:
    if mode == "zip" and len(files) != 1:
        raise HTTPException(status_code=400, detail="ZIP mode requires exactly one archive")
    require_free_space(Path(tempfile.gettempdir()), "stage uploaded files")
    with tempfile.TemporaryDirectory(prefix="alteryx-snapshot-") as directory:
        staged = await stage_uploads(files, Path(directory))
        try:
            return await run_in_threadpool(
                run_service().preview, staged[0] if mode == "zip" else Path(directory)
            )
        except InsufficientStorageError as error:
            raise limit_http_error(error) from error
        except (InputRejectedError, ValueError, OSError) as error:
            raise HTTPException(
                status_code=400, detail=public_error_detail(error, logger)
            ) from error
