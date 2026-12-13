"""Callables the server injects into the UI router, plus the shared page guards."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from fastapi import HTTPException

from accelerator.delivery.github import GitHubDeploymentResult, GitHubDeploymentSelection
from accelerator.delivery.gitlab import GitLabDeploymentResult, GitLabDeploymentSelection
from accelerator.runtime.features import FeatureKey, feature_name
from accelerator.runtime.runs import RunService
from etl_migration_core.targets.registry import TargetPlatformRegistry

# UI records keep the logger name operators already filter on.
logger = logging.getLogger("accelerator.ui.router")
RUN_NOT_FOUND = "Assessment run not found"
T = TypeVar("T")


@dataclass(frozen=True)
class UIDependencies:
    """Server-owned services the pages use; the UI package never imports the server."""

    get_run_service: Callable[[], RunService]
    notify_worker: Callable[[], None]
    get_target_registry: Callable[[], TargetPlatformRegistry]
    dispatch_github: Callable[[str, GitHubDeploymentSelection], GitHubDeploymentResult]
    dispatch_gitlab: Callable[[str, GitLabDeploymentSelection], GitLabDeploymentResult]

    def require_feature(self, key: FeatureKey) -> None:
        """Reject the request with 403 when an administrator disabled ``key``."""
        if not self.get_run_service().feature_flags().is_enabled(key):
            raise HTTPException(
                status_code=403,
                detail=f"{feature_name(key)} is disabled by an administrator",
            )

    @staticmethod
    def lookup_run(
        read: Callable[[str], T], identity: str, *, detail: str = RUN_NOT_FOUND
    ) -> T:
        """Return ``read(identity)``, answering 404 when the run does not exist."""
        try:
            return read(identity)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=detail) from error
