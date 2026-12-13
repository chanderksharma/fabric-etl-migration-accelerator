"""Fabric generation, generation jobs, publications, packages, dry runs, and CI dispatch."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from typing import Annotated, BinaryIO, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from accelerator.delivery.base import (
    DeploymentConfigurationError,
    DeploymentDispatchError,
    DeploymentSelectionBase,
)
from accelerator.delivery.github import (
    GitHubDeploymentResult,
    GitHubDeploymentSelection,
    GitHubDeploymentService,
)
from accelerator.delivery.gitlab import (
    GitLabDeploymentResult,
    GitLabDeploymentSelection,
    GitLabDeploymentService,
)
from accelerator.delivery.provenance import PublicationDispatch
from accelerator.intake.uploads import BoundedUploadRoute
from accelerator.runtime.limits import InsufficientStorageError, QueueFullError
from accelerator.runtime.models import GenerationJob
from accelerator.server.dependencies import (
    limit_http_error,
    logger,
    notify_worker,
    require_feature,
    require_run,
    run_service,
)
from accelerator.server.deployment import DeploymentTarget, plan_deployment_dispatch
from accelerator.server.schemas import DevSelection, PublicationReference
from accelerator.settings import Settings, bind_log_context, public_error_detail
from etl_target_fabric.compilers.alteryx import Candidate, Target
from etl_target_fabric.delivery.deployer import DryRunResult, dry_run

router = APIRouter(route_class=BoundedUploadRoute)
STREAM_CHUNK_BYTES = 64 * 1024


@router.post("/api/runs/{identity}/jobs", response_model=GenerationJob, status_code=202)
def create_generation_job(identity: str, target: Target = "notebook") -> GenerationJob:
    require_feature("fabric_deployment")
    require_run(identity, include_result=False)
    try:
        job = run_service().create_generation_job(identity, target)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except QueueFullError as error:
        raise limit_http_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    notify_worker()
    return job


@router.post("/api/runs/{identity}/jobs/{job_id}/cancel", response_model=GenerationJob)
def cancel_generation_job(identity: str, job_id: str) -> GenerationJob:
    """Cancel a queued or running generation job; finished jobs are returned unchanged."""
    require_feature("fabric_deployment")
    try:
        return run_service().cancel_generation_job(identity, job_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.get("/api/runs/{identity}/jobs", response_model=list[GenerationJob])
def list_generation_jobs(identity: str) -> list[GenerationJob]:
    require_feature("fabric_deployment")
    try:
        return run_service().generation_jobs(identity)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.get(
    "/api/runs/{identity}/workflows/{workflow_index}/candidates",
    response_model=list[Candidate],
)
def workflow_candidates(
    identity: str,
    workflow_index: int,
    target: Target = "notebook",
) -> list[Candidate]:
    require_feature("fabric_deployment")
    try:
        return run_service().workflow_candidates(identity, workflow_index, target)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/api/runs/{identity}/generate", response_model=list[Candidate])
def generate_run(
    identity: str,
    target: Target = "notebook",
    write_plan: bool = True,
) -> list[Candidate]:
    require_feature("fabric_deployment")
    require_run(identity)
    try:
        return run_service().write_artifacts(identity, target, write_plan=write_plan).candidates
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error


@router.post("/api/runs/{identity}/previews", response_model=list[Candidate])
def preview_run(identity: str, target: Target = "notebook") -> list[Candidate]:
    require_feature("fabric_deployment")
    require_run(identity)
    try:
        return run_service().preview_candidates(identity, target)
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error


@router.post("/api/runs/{identity}/publications", response_model=PublicationReference)
def publish_run(identity: str) -> PublicationReference:
    require_feature("fabric_deployment")
    require_run(identity)
    try:
        publication = run_service().publish_artifacts(identity)
        return PublicationReference(run_id=publication.run_id, digest=publication.digest)
    except InsufficientStorageError as error:
        raise limit_http_error(error) from error
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error


@router.get("/api/runs/{identity}/publications/{digest}", response_model=PublicationReference)
def verify_run_publication(identity: str, digest: str) -> PublicationReference:
    require_feature("fabric_deployment")
    require_run(identity)
    try:
        publication = run_service().verify_publication(identity, digest)
        return PublicationReference(run_id=publication.run_id, digest=publication.digest)
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error


@router.get("/api/runs/{identity}/publications/{digest}/download")
def download_run_publication(identity: str, digest: str) -> Response:
    require_feature("fabric_deployment")
    require_run(identity)
    try:
        package = run_service().open_publication_package(identity, digest)
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error
    size = package.seek(0, os.SEEK_END)
    package.seek(0)
    return StreamingResponse(
        _stream_file(package),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="publication-{digest}.zip"',
            "Content-Length": str(size),
        },
    )


def _stream_file(package: BinaryIO) -> Iterator[bytes]:
    """Yield a spooled archive in chunks and close it, even if the client disconnects."""
    try:
        while chunk := package.read(STREAM_CHUNK_BYTES):
            yield chunk
    finally:
        package.close()


@router.post("/api/runs/{identity}/dry-run", response_model=DryRunResult)
def deployment_preview(identity: str, selection: DevSelection) -> DryRunResult:
    require_feature("fabric_deployment")
    return dry_run(
        preview_run(identity, selection.target),
        approved_workspace=Settings.from_environment().dev_workspace_id,
        requested_workspace=selection.workspace,
    )


def _dispatch_ci_deployment[ResultT: BaseModel](
    identity: str,
    selection: DeploymentSelectionBase,
    dispatch_fn: Callable[
        [DeploymentSelectionBase, str, str, PublicationDispatch | None], ResultT
    ],
    provider: Literal["github", "gitlab"],
) -> ResultT:
    selected_target, artifact_path, publication = _plan_deployment_dispatch(
        identity,
        selection.source_workflow,
        selection.target,
        isolate_local_artifacts=selection.isolate_local_artifacts,
        publication_digest=selection.publication_digest,
    )
    effective_selection = selection.model_copy(update={"target": selected_target})
    workspace_id = Settings.from_environment().dev_workspace_id or ""
    audit_details: dict[str, object] = {
        "provider": provider,
        "target": selected_target,
        "publication_digest": selection.publication_digest,
    }
    with bind_log_context(run_id=identity):
        try:
            result = dispatch_fn(effective_selection, workspace_id, artifact_path, publication)
        except (DeploymentConfigurationError, DeploymentDispatchError) as error:
            logger.warning("Deployment dispatch via %s failed for run %s", provider, identity)
            run_service().audit.record(
                "deployment.dispatch",
                run_id=identity,
                details={**audit_details, "outcome": "failed", "error": type(error).__name__},
            )
            status = 503 if isinstance(error, DeploymentConfigurationError) else 502
            raise HTTPException(status_code=status, detail=str(error)) from error
        logger.info("Deployment dispatched via %s for run %s", provider, identity)
        run_service().audit.record(
            "deployment.dispatch",
            run_id=identity,
            details={**audit_details, "outcome": "dispatched"},
        )
        return result


@router.post(
    "/api/runs/{identity}/deploy/github",
    response_model=GitHubDeploymentResult,
    status_code=202,
)
def deploy_with_github(
    identity: str, selection: GitHubDeploymentSelection
) -> GitHubDeploymentResult:
    require_feature("fabric_deployment")

    def _dispatch(
        effective: DeploymentSelectionBase,
        workspace_id: str,
        artifact_path: str,
        publication: PublicationDispatch | None,
    ) -> GitHubDeploymentResult:
        assert isinstance(effective, GitHubDeploymentSelection)
        return GitHubDeploymentService.from_environment().deploy(
            selection=effective,
            workspace_id=workspace_id,
            artifact_path=artifact_path,
            publication=publication,
        )

    return _dispatch_ci_deployment(identity, selection, _dispatch, "github")


@router.post(
    "/api/runs/{identity}/deploy/gitlab",
    response_model=GitLabDeploymentResult,
    status_code=202,
)
def deploy_with_gitlab(
    identity: str,
    selection: GitLabDeploymentSelection,
) -> GitLabDeploymentResult:
    require_feature("fabric_deployment")

    def _dispatch(
        effective: DeploymentSelectionBase,
        workspace_id: str,
        artifact_path: str,
        publication: PublicationDispatch | None,
    ) -> GitLabDeploymentResult:
        assert isinstance(effective, GitLabDeploymentSelection)
        return GitLabDeploymentService.from_environment().deploy(
            selection=effective,
            workspace_id=workspace_id,
            artifact_path=artifact_path,
            publication=publication,
        )

    return _dispatch_ci_deployment(identity, selection, _dispatch, "gitlab")


def _plan_deployment_dispatch(
    identity: str,
    source_workflow: str,
    requested_target: DeploymentTarget,
    *,
    isolate_local_artifacts: bool,
    publication_digest: str | None,
) -> tuple[DeploymentTarget, str, PublicationDispatch | None]:
    return plan_deployment_dispatch(
        run_service(),
        identity,
        source_workflow,
        requested_target,
        isolate_local_artifacts=isolate_local_artifacts,
        publication_digest=publication_digest,
    )


@router.get("/api/runs/{identity}/candidates")
def download_candidates(identity: str, target: Target = "notebook") -> Response:
    require_feature("fabric_deployment")
    require_run(identity)
    try:
        content = run_service().candidate_package(identity, target)
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error
    return Response(
        content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{target}-previews.zip"'},
    )


@router.get("/api/runs/{identity}/bundle")
def download_workflow_bundle(
    identity: str,
    workflow: Annotated[str, Query(min_length=1, max_length=4096)],
) -> Response:
    require_feature("fabric_deployment")
    require_run(identity)
    try:
        content, filename = run_service().workflow_package(identity, workflow)
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=409, detail=public_error_detail(error, logger)) from error
    return Response(
        content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
