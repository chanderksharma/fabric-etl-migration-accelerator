"""Shared CI/CD deployment dispatcher contracts, validation models, and HTTP client."""

from __future__ import annotations

import json
import math
import random
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Protocol, Self, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import BaseModel, Field, field_validator, model_validator

from accelerator.delivery.provenance import PublicationDispatch

DeploymentTarget = Literal["notebook", "dataflow", "pipeline", "bundle"]
REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
USER_AGENT = "fabric-etl-migration-accelerator"
MAX_ATTEMPTS = 3
RETRY_BASE_DELAY_SECONDS = 0.5
MAX_RETRY_DELAY_SECONDS = 30.0
ERROR_BODY_LIMIT = 200
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
# 429/503 mean the provider did not act on the request, so even non-idempotent dispatches
# can be retried safely; 502/504/timeouts are ambiguous and only retried for idempotent methods.
UNPROCESSED_STATUS_CODES = frozenset({429, 503})
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
_SECRET_HEADER_PATTERN = re.compile(r"authorization|token|secret|key", re.IGNORECASE)


class DeploymentConfigurationError(RuntimeError):
    """Raised when server-side CI/CD dispatcher configuration is incomplete."""


class DeploymentDispatchError(RuntimeError):
    """Raised when a remote CI/CD provider rejects validation or dispatch."""


class DeploymentSelectionBase(BaseModel):
    """Common validated dispatch parameters shared across CI/CD providers."""

    source_workflow: str = Field(min_length=1, max_length=500)
    target: DeploymentTarget = "notebook"
    ref: str | None = Field(default=None, min_length=1, max_length=120)
    expected_commit: str | None = Field(
        default=None, min_length=40, max_length=40, pattern=r"^[0-9a-f]{40}$"
    )
    isolate_local_artifacts: bool = False
    publication_digest: str | None = Field(
        default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"
    )
    conflict_behavior: Literal["Fail", "Skip", "Update"] = "Fail"

    @model_validator(mode="after")
    def validate_publication_revision(self) -> Self:
        if self.publication_digest is not None and self.expected_commit is None:
            raise ValueError("A publication digest requires an expected commit")
        return self

    @field_validator("ref")
    @classmethod
    def validate_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not REF_PATTERN.fullmatch(value) or ".." in value:
            raise ValueError("Git ref contains unsupported characters")
        return value


def format_fabric_target(target: DeploymentTarget) -> str:
    """Format an internal deployment target name for CI workflow inputs."""
    return "DataPipeline" if target == "pipeline" else target.title()


def validate_publication_dispatch(
    publication: PublicationDispatch | None,
    *,
    publication_digest: str | None,
    expected_commit: str | None,
    error_cls: type[DeploymentDispatchError],
) -> None:
    """Ensure publication provenance inputs are mutually consistent before dispatch."""
    if publication is not None:
        if publication_digest is None or expected_commit is None:
            raise error_cls("Publication dispatch requires a digest and commit")
        if not publication.artifact_root.endswith(f"/{publication_digest}"):
            raise error_cls("Publication path does not match the selected digest")
    elif publication_digest is not None:
        raise error_cls("Publication dispatch is missing verified provenance")


def http_json_request(
    *,
    provider_label: str,
    api_base: str,
    method: str,
    path: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
    allow_empty: bool = False,
    timeout_seconds: int = 20,
    error_cls: type[DeploymentDispatchError] = DeploymentDispatchError,
    max_attempts: int = MAX_ATTEMPTS,
    sleep: Callable[[float], None] | None = None,
) -> dict[str, Any] | None:
    """Execute one bounded JSON HTTPS request, retrying transient provider failures."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    secrets = _header_secrets(headers)
    idempotent = method.upper() in IDEMPOTENT_METHODS
    pause = sleep or time.sleep
    attempt = 1
    while True:
        request = Request(
            f"{api_base}{path}",
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with urlopen(request, timeout=timeout_seconds) as response:
                payload = response.read()
            break
        except HTTPError as error:
            retryable = error.code in (
                RETRYABLE_STATUS_CODES if idempotent else UNPROCESSED_STATUS_CODES
            )
            if retryable and attempt < max_attempts:
                pause(_retry_delay(attempt, error.headers.get("Retry-After")))
                attempt += 1
                continue
            message = _safe_excerpt(error.read().decode("utf-8", errors="replace"), secrets)
            raise error_cls(
                f"{provider_label} API {method} {path} failed ({error.code}): {message}"
            ) from error
        except (URLError, TimeoutError) as error:
            reason = error.reason if isinstance(error, URLError) else error
            if isinstance(reason, TimeoutError) and idempotent and attempt < max_attempts:
                pause(_retry_delay(attempt, None))
                attempt += 1
                continue
            raise error_cls(
                f"{provider_label} API {method} {path} failed: "
                f"{_safe_excerpt(str(reason) or type(reason).__name__, secrets)}"
            ) from error
    if not payload:
        if allow_empty:
            return None
        raise error_cls(f"{provider_label} API returned an empty response")
    parsed = json.loads(payload)
    if not isinstance(parsed, dict):
        raise error_cls(f"{provider_label} API returned an unexpected response")
    return parsed


def _header_secrets(headers: Mapping[str, str]) -> tuple[str, ...]:
    values: set[str] = set()
    for name, value in headers.items():
        if not _SECRET_HEADER_PATTERN.search(name) or not value.strip():
            continue
        values.add(value.strip())
        _, _, credential = value.strip().partition(" ")
        if credential.strip():
            values.add(credential.strip())
    return tuple(sorted(values, key=len, reverse=True))


def _safe_excerpt(text: str, secrets: tuple[str, ...]) -> str:
    """Redact credentials, then bound provider-controlled text included in errors."""
    for secret in secrets:
        text = text.replace(secret, "[REDACTED]")
    text = " ".join(text.split())
    if len(text) > ERROR_BODY_LIMIT:
        return f"{text[:ERROR_BODY_LIMIT]}..."
    return text


def _retry_delay(attempt: int, retry_after: str | None) -> float:
    """Honour a provider Retry-After hint, else use exponential backoff with jitter."""
    if retry_after:
        value = retry_after.strip()
        seconds: float | None
        try:
            seconds = float(value)
        except ValueError:
            try:
                seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError):
                seconds = None
        if seconds is not None and math.isfinite(seconds):
            return min(max(seconds, 0.0), MAX_RETRY_DELAY_SECONDS)
    backoff = RETRY_BASE_DELAY_SECONDS * 2.0 ** (attempt - 1)
    jitter = random.uniform(0, RETRY_BASE_DELAY_SECONDS)
    return min(backoff + jitter, MAX_RETRY_DELAY_SECONDS)


@runtime_checkable
class CiDeploymentDispatcher(Protocol):
    """Pluggable contract implemented by CI/CD deployment dispatchers."""

    provider_id: str

    def deploy(
        self,
        *,
        selection: Any,
        workspace_id: str,
        artifact_path: str,
        publication: PublicationDispatch | None = None,
    ) -> BaseModel: ...
