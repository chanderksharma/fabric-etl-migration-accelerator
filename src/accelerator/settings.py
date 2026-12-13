"""Runtime configuration read once from the environment, plus structured logging setup."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from etl_migration_core.plugins import plugin_allowlist_from_environment

DEFAULT_STATE_DIR = Path(".accelerator")
DEFAULT_ARTIFACT_DIR = Path("generated-fabric-workflows")
DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("127.0.0.1", "localhost")
DEFAULT_WORKER_CONCURRENCY = 2
MAX_WORKER_CONCURRENCY = 16
DEFAULT_ITEM_TIMEOUT_SECONDS = 120.0
DEFAULT_RUN_TIMEOUT_SECONDS = 3600.0
DEFAULT_MAX_QUEUED = 100
DEFAULT_MAX_PARALLEL_ITEMS = 4
MAX_PARALLEL_ITEMS = 64
DEFAULT_GC_INTERVAL_HOURS = 24.0
DEFAULT_RETENTION_DAYS = 30.0
DEFAULT_MIN_FREE_BYTES = 1024**3
DEFAULT_OIDC_ROLE_CLAIM = "roles"
DEFAULT_OIDC_ALLOWED_ALGS: tuple[str, ...] = ("RS256",)
DEFAULT_OIDC_READER_ROLE = "Accelerator.Reader"
DEFAULT_OIDC_OPERATOR_ROLE = "Accelerator.Operator"
DEFAULT_OIDC_ADMIN_ROLE = "Accelerator.Admin"
# Asymmetric algorithms only: a shared-secret (HS*) or unsigned token must never validate.
SUPPORTED_OIDC_ALGS: frozenset[str] = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"}
)
DeploymentMode = Literal["local", "desktop", "server"]
LogFormat = Literal["text", "json"]
StateBackend = Literal["sqlite", "postgres"]
ObjectBackend = Literal["local", "azure-blob"]
ProcessRole = Literal["all", "api", "worker"]
_VALID_STATE_BACKENDS: frozenset[str] = frozenset({"sqlite", "postgres"})
_VALID_OBJECT_BACKENDS: frozenset[str] = frozenset({"local", "azure-blob"})
_VALID_ROLES: frozenset[str] = frozenset({"all", "api", "worker"})
DEFAULT_DB_POOL_SIZE = 10
DEFAULT_BLOB_CONTAINER = "accelerator"
_VALID_DEPLOYMENT_MODES: frozenset[str] = frozenset({"local", "desktop", "server"})
_VALID_LOG_FORMATS: frozenset[str] = frozenset({"text", "json"})
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOGGER_ROOTS = (
    "accelerator",
    "etl_migration_core",
    "etl_portfolio_assessment",
    "etl_target_fabric",
)
_HANDLED_LOGGERS: dict[str, logging.Handler] = {}
_LOG_CONTEXT: ContextVar[dict[str, str] | None] = ContextVar(
    "accelerator_log_context", default=None
)


def _setting(env: Mapping[str, str], name: str) -> str | None:
    return (env.get(name) or "").strip() or None


def _parse_bool(raw: str | None, *, default: bool) -> bool:
    if raw is None:
        return default
    normalized = raw.casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean setting value: {raw!r}")


def _parse_hosts(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_ALLOWED_HOSTS
    hosts = tuple(token.strip().casefold() for token in raw.split(",") if token.strip())
    if not hosts:
        return DEFAULT_ALLOWED_HOSTS
    return hosts


def _parse_mode(raw: str | None) -> DeploymentMode:
    mode = (raw or "local").casefold()
    if mode not in _VALID_DEPLOYMENT_MODES:
        raise ValueError("ACCELERATOR_MODE must be one of: local, desktop, server")
    return mode  # type: ignore[return-value]


def _parse_log_format(raw: str | None) -> LogFormat:
    fmt = (raw or "text").casefold()
    if fmt not in _VALID_LOG_FORMATS:
        raise ValueError("ACCELERATOR_LOG_FORMAT must be one of: text, json")
    return fmt  # type: ignore[return-value]


def _parse_worker_concurrency(raw: str | None) -> int:
    if raw is None:
        return DEFAULT_WORKER_CONCURRENCY
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError("ACCELERATOR_WORKER_CONCURRENCY must be an integer") from error
    if not 1 <= value <= MAX_WORKER_CONCURRENCY:
        raise ValueError(
            f"ACCELERATOR_WORKER_CONCURRENCY must be between 1 and {MAX_WORKER_CONCURRENCY}"
        )
    return value


def _parse_number(raw: str | None, name: str, *, default: float) -> float:
    """Parse a non-negative number; ``0`` conventionally disables the related limit."""
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a number") from error
    if not value >= 0 or value == float("inf"):
        raise ValueError(f"{name} must be a finite number greater than or equal to 0")
    return value


def _parse_int(raw: str | None, name: str, *, default: int, minimum: int, maximum: int) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _parse_csv(raw: str | None) -> tuple[str, ...]:
    return tuple(token.strip() for token in (raw or "").split(",") if token.strip())


def _parse_https_url(raw: str | None, name: str) -> str | None:
    if raw is None:
        return None
    if not raw.casefold().startswith("https://"):
        raise ValueError(f"{name} must be an https:// URL")
    return raw


def _parse_choice[T: str](
    raw: str | None, name: str, valid: frozenset[str], default: T
) -> T:
    value = (raw or default).casefold()
    if value not in valid:
        raise ValueError(f"{name} must be one of: {', '.join(sorted(valid))}")
    return value  # type: ignore[return-value]


def _parse_database_url(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not raw.casefold().startswith(("postgresql://", "postgres://")):
        raise ValueError("ACCELERATOR_DATABASE_URL must be a postgresql:// URL")
    return raw


def _parse_oidc_algs(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_OIDC_ALLOWED_ALGS
    algs = tuple(token.upper() for token in _parse_csv(raw))
    unsupported = sorted(set(algs) - SUPPORTED_OIDC_ALGS)
    if not algs or unsupported:
        raise ValueError(
            "ACCELERATOR_OIDC_ALLOWED_ALGS must list asymmetric JWS algorithms from: "
            + ", ".join(sorted(SUPPORTED_OIDC_ALGS))
        )
    return algs


def current_log_context() -> dict[str, str]:
    """Return a copy of active correlation fields bound to the current execution context."""
    active = _LOG_CONTEXT.get()
    return dict(active) if active else {}


@contextmanager
def bind_log_context(**fields: str | None) -> Iterator[None]:
    """Bind correlation identifiers (e.g. request_id, run_id) for structured logs."""
    merged = current_log_context()
    for key, value in fields.items():
        if value is not None and value.strip():
            merged[key] = value.strip()
    token = _LOG_CONTEXT.set(merged)
    try:
        yield
    finally:
        _LOG_CONTEXT.reset(token)


def internal_error_detail(summary: str = "An internal error occurred") -> str:
    """Return a generic client-facing message that correlates to server logs by request ID."""
    request_id = current_log_context().get("request_id")
    reference = f" (request ID {request_id})" if request_id else ""
    return f"{summary}{reference}. See the server log for details."


def public_error_detail(error: BaseException, log: logging.Logger) -> str:
    """Expose validation messages; log and hide operating-system failure details."""
    if isinstance(error, OSError):
        log.error("Request failed with %s", type(error).__name__, exc_info=error)
        return internal_error_detail()
    return str(error)


@dataclass(frozen=True, slots=True)
class Settings:
    """Deployment-independent settings shared by the CLI, API, and desktop shell."""

    state_dir: Path = DEFAULT_STATE_DIR
    artifact_dir: Path = DEFAULT_ARTIFACT_DIR
    plugin_allowlist: frozenset[str] | None = None
    log_level: str = "INFO"
    log_format: LogFormat = "text"
    worker_concurrency: int = DEFAULT_WORKER_CONCURRENCY
    deployment_mode: DeploymentMode = "local"
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
    allow_local_filesystem: bool = True
    api_bearer_token: str | None = None
    desktop_token: str | None = None
    dev_workspace_id: str | None = None
    item_timeout_seconds: float = DEFAULT_ITEM_TIMEOUT_SECONDS
    run_timeout_seconds: float = DEFAULT_RUN_TIMEOUT_SECONDS
    max_queued: int = DEFAULT_MAX_QUEUED
    max_parallel_items: int = DEFAULT_MAX_PARALLEL_ITEMS
    gc_interval_hours: float = DEFAULT_GC_INTERVAL_HOURS
    retention_days: float = DEFAULT_RETENTION_DAYS
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES
    metrics_enabled: bool = False
    oidc_issuer: str | None = None
    oidc_audiences: tuple[str, ...] = ()
    oidc_jwks_url: str | None = None
    oidc_role_claim: str = DEFAULT_OIDC_ROLE_CLAIM
    oidc_allowed_algs: tuple[str, ...] = DEFAULT_OIDC_ALLOWED_ALGS
    oidc_reader_role: str = DEFAULT_OIDC_READER_ROLE
    oidc_operator_role: str = DEFAULT_OIDC_OPERATOR_ROLE
    oidc_admin_role: str = DEFAULT_OIDC_ADMIN_ROLE
    allow_static_token: bool = True
    # Scale-out: shared state (PostgreSQL), shared objects (Azure Blob) and process roles.
    state_backend: StateBackend = "sqlite"
    database_url: str | None = None
    db_pool_size: int = DEFAULT_DB_POOL_SIZE
    # PostgreSQL only: migrate on startup instead of failing fast when the schema is behind.
    db_auto_migrate: bool = False
    object_backend: ObjectBackend = "local"
    blob_account_url: str | None = None
    blob_container: str = DEFAULT_BLOB_CONTAINER
    blob_connection_string: str | None = None
    role: ProcessRole = "all"
    session_secret: str | None = None
    instance_id: str | None = None

    @property
    def runs_api(self) -> bool:
        """Whether this process serves HTTP."""
        return self.role in {"all", "api"}

    @property
    def runs_workers(self) -> bool:
        """Whether this process claims and executes queued runs and jobs."""
        return self.role in {"all", "worker"}

    @property
    def oidc_configured(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_audiences)

    @property
    def static_token_enabled(self) -> bool:
        """Whether ``ACCELERATOR_API_TOKEN`` is accepted as the break-glass administrator."""
        return self.allow_static_token and bool(self.api_bearer_token)

    @property
    def audit_actor(self) -> str:
        """Coarse caller identity recorded in audit events outside an authenticated request."""
        if self.deployment_mode == "server":
            return "server-token"
        if self.deployment_mode == "desktop" or self.desktop_token:
            return "desktop"
        return "local"

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> Settings:
        """Read ``ACCELERATOR_*`` variables; blank values mean unset."""
        env = os.environ if environ is None else environ
        mode = _parse_mode(_setting(env, "ACCELERATOR_MODE"))
        oidc_issuer = _parse_https_url(
            _setting(env, "ACCELERATOR_OIDC_ISSUER"), "ACCELERATOR_OIDC_ISSUER"
        )
        oidc_audiences = _parse_csv(_setting(env, "ACCELERATOR_OIDC_AUDIENCE"))
        if bool(oidc_issuer) != bool(oidc_audiences):
            raise ValueError(
                "ACCELERATOR_OIDC_ISSUER and ACCELERATOR_OIDC_AUDIENCE must be set together"
            )
        state_backend: StateBackend = _parse_choice(
            _setting(env, "ACCELERATOR_STATE_BACKEND"),
            "ACCELERATOR_STATE_BACKEND",
            _VALID_STATE_BACKENDS,
            "sqlite",
        )
        database_url = _parse_database_url(_setting(env, "ACCELERATOR_DATABASE_URL"))
        if state_backend == "postgres" and database_url is None:
            raise ValueError("ACCELERATOR_STATE_BACKEND=postgres requires ACCELERATOR_DATABASE_URL")
        object_backend: ObjectBackend = _parse_choice(
            _setting(env, "ACCELERATOR_OBJECT_BACKEND"),
            "ACCELERATOR_OBJECT_BACKEND",
            _VALID_OBJECT_BACKENDS,
            "local",
        )
        blob_account_url = _parse_https_url(
            _setting(env, "ACCELERATOR_BLOB_ACCOUNT_URL"), "ACCELERATOR_BLOB_ACCOUNT_URL"
        )
        blob_connection_string = _setting(env, "ACCELERATOR_BLOB_CONNECTION_STRING")
        if object_backend == "azure-blob" and not (blob_account_url or blob_connection_string):
            raise ValueError(
                "ACCELERATOR_OBJECT_BACKEND=azure-blob requires ACCELERATOR_BLOB_ACCOUNT_URL "
                "(managed identity) or ACCELERATOR_BLOB_CONNECTION_STRING"
            )
        role: ProcessRole = _parse_choice(
            _setting(env, "ACCELERATOR_ROLE"), "ACCELERATOR_ROLE", _VALID_ROLES, "all"
        )
        if role != "all" and (state_backend != "postgres" or object_backend != "azure-blob"):
            raise ValueError(
                "ACCELERATOR_ROLE=api|worker requires ACCELERATOR_STATE_BACKEND=postgres and "
                "ACCELERATOR_OBJECT_BACKEND=azure-blob so replicas share state and files"
            )
        session_secret = _setting(env, "ACCELERATOR_SESSION_SECRET")
        if session_secret is not None and len(session_secret.encode()) < 32:
            raise ValueError("ACCELERATOR_SESSION_SECRET must be at least 32 bytes")
        if role != "all" and session_secret is None:
            raise ValueError(
                "ACCELERATOR_ROLE=api|worker requires ACCELERATOR_SESSION_SECRET so every "
                "replica issues and accepts the same browser session tokens"
            )
        return cls(
            state_backend=state_backend,
            database_url=database_url,
            db_pool_size=_parse_int(
                _setting(env, "ACCELERATOR_DB_POOL_SIZE"),
                "ACCELERATOR_DB_POOL_SIZE",
                default=DEFAULT_DB_POOL_SIZE,
                minimum=1,
                maximum=200,
            ),
            object_backend=object_backend,
            blob_account_url=blob_account_url,
            blob_container=(
                _setting(env, "ACCELERATOR_BLOB_CONTAINER") or DEFAULT_BLOB_CONTAINER
            ),
            blob_connection_string=blob_connection_string,
            role=role,
            session_secret=session_secret,
            instance_id=_setting(env, "ACCELERATOR_INSTANCE_ID"),
            db_auto_migrate=_parse_bool(
                _setting(env, "ACCELERATOR_DB_AUTO_MIGRATE"), default=False
            ),
            state_dir=Path(_setting(env, "ACCELERATOR_STATE_DIR") or DEFAULT_STATE_DIR),
            artifact_dir=Path(_setting(env, "ACCELERATOR_ARTIFACT_DIR") or DEFAULT_ARTIFACT_DIR),
            plugin_allowlist=plugin_allowlist_from_environment(env),
            log_level=(_setting(env, "ACCELERATOR_LOG_LEVEL") or "INFO").upper(),
            log_format=_parse_log_format(_setting(env, "ACCELERATOR_LOG_FORMAT")),
            worker_concurrency=_parse_worker_concurrency(
                _setting(env, "ACCELERATOR_WORKER_CONCURRENCY")
            ),
            deployment_mode=mode,
            allowed_hosts=_parse_hosts(_setting(env, "ACCELERATOR_ALLOWED_HOSTS")),
            allow_local_filesystem=_parse_bool(
                _setting(env, "ACCELERATOR_ALLOW_LOCAL_FILESYSTEM"),
                default=mode != "server",
            ),
            api_bearer_token=_setting(env, "ACCELERATOR_API_TOKEN"),
            desktop_token=_setting(env, "ACCELERATOR_DESKTOP_TOKEN"),
            dev_workspace_id=(
                _setting(env, "FABRIC_WORKSPACE_ID")
                or _setting(env, "ACCELERATOR_DEV_WORKSPACE")
            ),
            item_timeout_seconds=_parse_number(
                _setting(env, "ACCELERATOR_ITEM_TIMEOUT_SECONDS"),
                "ACCELERATOR_ITEM_TIMEOUT_SECONDS",
                default=DEFAULT_ITEM_TIMEOUT_SECONDS,
            ),
            run_timeout_seconds=_parse_number(
                _setting(env, "ACCELERATOR_RUN_TIMEOUT_SECONDS"),
                "ACCELERATOR_RUN_TIMEOUT_SECONDS",
                default=DEFAULT_RUN_TIMEOUT_SECONDS,
            ),
            max_queued=_parse_int(
                _setting(env, "ACCELERATOR_MAX_QUEUED"),
                "ACCELERATOR_MAX_QUEUED",
                default=DEFAULT_MAX_QUEUED,
                minimum=1,
                maximum=100_000,
            ),
            max_parallel_items=_parse_int(
                _setting(env, "ACCELERATOR_MAX_PARALLEL_ITEMS"),
                "ACCELERATOR_MAX_PARALLEL_ITEMS",
                default=DEFAULT_MAX_PARALLEL_ITEMS,
                minimum=1,
                maximum=MAX_PARALLEL_ITEMS,
            ),
            gc_interval_hours=_parse_number(
                _setting(env, "ACCELERATOR_GC_INTERVAL_HOURS"),
                "ACCELERATOR_GC_INTERVAL_HOURS",
                default=DEFAULT_GC_INTERVAL_HOURS,
            ),
            retention_days=_parse_number(
                _setting(env, "ACCELERATOR_RETENTION_DAYS"),
                "ACCELERATOR_RETENTION_DAYS",
                default=DEFAULT_RETENTION_DAYS,
            ),
            min_free_bytes=int(
                _parse_number(
                    _setting(env, "ACCELERATOR_MIN_FREE_BYTES"),
                    "ACCELERATOR_MIN_FREE_BYTES",
                    default=DEFAULT_MIN_FREE_BYTES,
                )
            ),
            metrics_enabled=_parse_bool(_setting(env, "ACCELERATOR_METRICS"), default=False),
            oidc_issuer=oidc_issuer,
            oidc_audiences=oidc_audiences,
            oidc_jwks_url=_parse_https_url(
                _setting(env, "ACCELERATOR_OIDC_JWKS_URL"), "ACCELERATOR_OIDC_JWKS_URL"
            ),
            oidc_role_claim=(
                _setting(env, "ACCELERATOR_OIDC_ROLE_CLAIM") or DEFAULT_OIDC_ROLE_CLAIM
            ),
            oidc_allowed_algs=_parse_oidc_algs(_setting(env, "ACCELERATOR_OIDC_ALLOWED_ALGS")),
            oidc_reader_role=(
                _setting(env, "ACCELERATOR_OIDC_READER_ROLE") or DEFAULT_OIDC_READER_ROLE
            ),
            oidc_operator_role=(
                _setting(env, "ACCELERATOR_OIDC_OPERATOR_ROLE") or DEFAULT_OIDC_OPERATOR_ROLE
            ),
            oidc_admin_role=(
                _setting(env, "ACCELERATOR_OIDC_ADMIN_ROLE") or DEFAULT_OIDC_ADMIN_ROLE
            ),
            # Without OIDC the static token stays the server-mode credential, as before.
            allow_static_token=_parse_bool(
                _setting(env, "ACCELERATOR_ALLOW_STATIC_TOKEN"),
                default=not (oidc_issuer and oidc_audiences),
            ),
        )


class _JsonLogFormatter(logging.Formatter):
    """Emit structured single-line JSON log records with active correlation context."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        context = current_log_context()
        if context:
            payload.update(context)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)


class _StderrHandler(logging.Handler):
    """Write to whatever ``sys.stderr`` is at emit time, so redirected streams never go stale."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            sys.stderr.write(self.format(record) + "\n")
        except Exception:  # noqa: BLE001 - a handler must never raise into the caller
            self.handleError(record)


def configure_logging(settings: Settings) -> None:
    """Send the application loggers to stderr once, without touching the root logger."""
    level = logging.getLevelName(settings.log_level)
    if not isinstance(level, int):
        level = logging.INFO
    formatter: logging.Formatter = (
        _JsonLogFormatter()
        if settings.log_format == "json"
        else logging.Formatter(LOG_FORMAT)
    )
    for name in LOGGER_ROOTS:
        logger = logging.getLogger(name)
        logger.setLevel(level)
        handler = _HANDLED_LOGGERS.get(name)
        if handler is None:
            handler = _StderrHandler()
            logger.addHandler(handler)
            _HANDLED_LOGGERS[name] = handler
        handler.setFormatter(formatter)
