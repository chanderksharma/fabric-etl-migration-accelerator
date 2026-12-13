"""FastAPI application: lifespan, request guard middleware, and route composition.

``accelerator.api:app`` and ``accelerator.server.api:app`` both resolve to :data:`app`.
"""

import asyncio
import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from accelerator import __version__
from accelerator.intake.uploads import BoundedUploadRoute
from accelerator.runtime.principal import (
    ANONYMOUS,
    Principal,
    bind_principal,
    local_principal,
)
from accelerator.server import dependencies
from accelerator.server.auth import (
    FORBIDDEN_DETAIL,
    AuthenticationError,
    AuthenticationUnavailableError,
    authenticate_request,
    authentication_warnings,
    match_route,
    request_policy,
)
from accelerator.server.csrf import current_session_token, session_token_valid
from accelerator.server.dependencies import (
    logger,
    new_run_service,
    notify_worker,
    run_service,
    target_registry,
)
from accelerator.server.readiness import readiness_checks, register_readiness_check
from accelerator.server.routes import (
    admin,
    capacity,
    deploy,
    health,
    intake,
    plugins,
    runs,
    targets,
)
from accelerator.server.worker import WorkerLoop, collect_garbage_periodically, start_listener
from accelerator.settings import Settings, bind_log_context, configure_logging
from accelerator.ui.router import STATIC_DIR as UI_STATIC_DIR
from accelerator.ui.router import create_ui_router

load_dotenv()

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
WORKER_STOP_TIMEOUT_SECONDS = 60.0
DESKTOP_TOKEN_COOKIE = "accelerator-desktop-token"
API_ROUTERS: tuple[APIRouter, ...] = (
    health.router,
    intake.router,
    plugins.router,
    admin.router,
    targets.router,
    runs.router,
    capacity.router,
    deploy.router,
)


def _no_listener() -> None:
    """Nothing to stop: this process runs no worker, or its backend only polls."""


@asynccontextmanager
async def lifespan(api: FastAPI) -> AsyncIterator[None]:
    settings = Settings.from_environment()
    configure_logging(settings)
    if not settings.runs_api:
        raise RuntimeError(
            "ACCELERATOR_ROLE=worker does not serve HTTP; start worker replicas with "
            "`tool worker`"
        )
    for warning in authentication_warnings(settings):
        logger.warning(warning)
    if not hasattr(api.state, "run_service") or api.state.run_service.closed:
        api.state.run_service = new_run_service()
    api.state.readiness_checks = readiness_checks
    worker: WorkerLoop | None = None
    worker_task: asyncio.Task[None] | None = None
    executor: ThreadPoolExecutor | None = None
    collector: asyncio.Task[None] | None = None
    stop_listening: Callable[[], None] = _no_listener
    if settings.runs_workers:
        concurrency = settings.worker_concurrency
        executor = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="accelerator")
        wakeup = asyncio.Event()
        loop = asyncio.get_running_loop()
        api.state.worker_wakeup = wakeup
        api.state.worker_loop = loop
        worker = WorkerLoop(lambda: api.state.run_service, executor, concurrency, wakeup)
        worker_task = asyncio.create_task(worker.run())
        stop_listening = start_listener(api.state.run_service, loop, wakeup)
        if settings.gc_interval_hours > 0:
            collector = asyncio.create_task(
                collect_garbage_periodically(lambda: api.state.run_service, settings)
            )
    else:
        logger.info("API-only replica (ACCELERATOR_ROLE=api): `tool worker` runs the queue")
    try:
        yield
    finally:
        api.state.worker_wakeup = None
        api.state.worker_loop = None
        if worker is not None and worker_task is not None:
            # Stop claiming instead of cancelling, so no claim is lost mid-flight.
            worker.stop()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(worker_task, timeout=WORKER_STOP_TIMEOUT_SECONDS)
        if collector is not None:
            collector.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await collector
        await run_in_threadpool(stop_listening)
        if executor is not None:
            await run_in_threadpool(executor.shutdown, wait=True)
        intake.shutdown_dialog_executor()
        api.state.run_service.close()


app = FastAPI(title="Alteryx to Fabric Accelerator", version=__version__, lifespan=lifespan)
app.router.route_class = BoundedUploadRoute
app.state.csrf_token = secrets.token_urlsafe(32)
dependencies.bind_app(app)
# Shared snapshot/publication store (Azure Blob); a no-op with local object storage.
register_readiness_check("object_store", lambda: run_service().check_objects_ready())


def _extract_host(host_header: str) -> str:
    """Return the normalized hostname from an HTTP Host header, stripping any port."""
    value = host_header.strip().casefold()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end != -1 else value
    return value.split(":", 1)[0]


def _host_allowed(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    if not host:
        return False
    for pattern in allowed_hosts:
        if pattern == "*":
            return True
        if pattern.startswith("*."):
            suffix = pattern[1:]
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == pattern:
            return True
    return False


def _request_id(request: Request) -> str:
    supplied = request.headers.get("x-request-id", "").strip()
    if supplied and _REQUEST_ID_PATTERN.fullmatch(supplied):
        return supplied
    return uuid.uuid4().hex


@app.middleware("http")
async def local_origin_guard(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    req_id = _request_id(request)
    with bind_log_context(request_id=req_id):
        try:
            settings = Settings.from_environment()
        except ValueError as error:
            return Response(str(error), status_code=503, headers={"X-Request-ID": req_id})
        host = _extract_host(request.headers.get("host", ""))
        if not _host_allowed(host, settings.allowed_hosts):
            return Response(
                "Invalid host header", status_code=400, headers={"X-Request-ID": req_id}
            )
        desktop_token = settings.desktop_token or ""
        desktop_header_authenticated = False
        if desktop_token:
            header_token = request.headers.get("x-accelerator-desktop-token", "")
            cookie_token = request.cookies.get(DESKTOP_TOKEN_COOKIE, "")
            query_token = request.query_params.get("desktop_token")
            if query_token is not None:
                if (
                    request.method != "GET"
                    or request.url.path != "/"
                    or not secrets.compare_digest(query_token.encode(), desktop_token.encode())
                ):
                    return Response(
                        "Desktop session token is invalid",
                        status_code=401,
                        headers={"X-Request-ID": req_id},
                    )
                bootstrap_response = RedirectResponse("/", status_code=307)
                bootstrap_response.set_cookie(
                    DESKTOP_TOKEN_COOKIE,
                    desktop_token,
                    httponly=True,
                    samesite="strict",
                    path="/",
                )
                bootstrap_response.headers["X-Request-ID"] = req_id
                _apply_security_headers(bootstrap_response)
                return bootstrap_response
            desktop_header_authenticated = secrets.compare_digest(
                header_token.encode(), desktop_token.encode()
            )
            if not (
                desktop_header_authenticated
                or secrets.compare_digest(cookie_token.encode(), desktop_token.encode())
            ):
                return Response(
                    "Desktop session token is required",
                    status_code=401,
                    headers={"X-Request-ID": req_id},
                )
        protected_path = (
            request.url.path.startswith(("/api/", "/ui/")) or request.url.path == "/metrics"
        )
        bearer_authenticated = False
        route, path_params = match_route(request.app.router.routes, request.scope)
        if settings.deployment_mode == "server":
            policy = request_policy(route, request.method, request.url.path)
            if policy is None:
                logger.error(
                    "Refusing %s %s: the route has no authorization policy",
                    request.method,
                    request.url.path,
                )
                return Response(
                    FORBIDDEN_DETAIL, status_code=403, headers={"X-Request-ID": req_id}
                )
            if policy == "public":
                principal = ANONYMOUS
            else:
                try:
                    principal = await run_in_threadpool(
                        authenticate_request, settings, request.headers.get("authorization", "")
                    )
                except AuthenticationUnavailableError as error:
                    return Response(str(error), status_code=503, headers={"X-Request-ID": req_id})
                except AuthenticationError as error:
                    logger.info("Rejected bearer credential: %s", error)
                    return Response(
                        "Bearer token is required",
                        status_code=401,
                        headers={"WWW-Authenticate": "Bearer", "X-Request-ID": req_id},
                    )
                if not principal.has_role(policy):
                    logger.warning(
                        "Denied %s %s to %s: %s role required",
                        request.method,
                        request.url.path,
                        principal.subject,
                        policy,
                    )
                    return Response(
                        FORBIDDEN_DETAIL, status_code=403, headers={"X-Request-ID": req_id}
                    )
                bearer_authenticated = True
        else:
            principal = local_principal(
                "desktop" if settings.deployment_mode == "desktop" or desktop_token else "local"
            )
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.headers.get('host')}":
            return Response(
                "Untrusted browser origin",
                status_code=403,
                headers={"X-Request-ID": req_id},
            )
        # Credentials a browser cannot attach cross-site (bearer, desktop header) identify
        # non-browser clients; any browser-originated or unauthenticated mutation needs the
        # session token: this process's, or with a session secret, one any replica signed.
        current_session_token(app.state, settings.session_secret)
        trusted_client = (bearer_authenticated or desktop_header_authenticated) and not origin
        if (
            request.method not in {"GET", "HEAD"}
            and (origin or protected_path)
            and not trusted_client
            and not session_token_valid(
                request.headers.get("x-accelerator-token", ""),
                app.state,
                settings.session_secret,
            )
        ):
            return Response(
                "Browser session token is required",
                status_code=403,
                headers={"X-Request-ID": req_id},
            )
        request.state.principal = principal
        with (
            bind_principal(principal),
            bind_log_context(user=principal.subject if bearer_authenticated else None),
        ):
            if await _run_hidden_from(principal, path_params):
                # Another caller's run reads exactly like a missing one.
                response: Response = JSONResponse({"detail": "Run not found"}, status_code=404)
            else:
                response = await call_next(request)
        response.headers["X-Request-ID"] = req_id
        _apply_security_headers(response, request.url.path)
        if request.url.path.startswith("/api/runs"):
            response.headers["Cache-Control"] = "no-store"
        return response


async def _run_hidden_from(principal: Principal, path_params: Mapping[str, object]) -> bool:
    """Whether a ``{identity}`` route names a run outside the caller's ownership scope."""
    identity = path_params.get("identity")
    scope = principal.run_scope()
    if not isinstance(identity, str) or scope is None or scope.unrestricted:
        return False
    return not await run_in_threadpool(run_service().run_visible, identity)


CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'"
)
# FastAPI's interactive API docs bootstrap from a CDN with an inline script and render no
# user content, so they get a separate policy instead of weakening the application policy.
API_DOCS_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
    "worker-src 'self' blob:; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'"
)
_API_DOCS_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc"})


def _apply_security_headers(response: Response, path: str = "") -> None:
    response.headers["Content-Security-Policy"] = (
        API_DOCS_CONTENT_SECURITY_POLICY if path in _API_DOCS_PATHS else CONTENT_SECURITY_POLICY
    )
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"


# Copy each router's operations onto the application instead of ``include_router``, which
# nests them in one lazy branch: every API operation stays listed in ``app.routes``.
for _router in API_ROUTERS:
    app.router.routes.extend(_router.routes)


def resolve_web_root() -> Path:
    """Resolve optional static web UI override or built-in Python UI directory."""
    configured = os.getenv("ACCELERATOR_WEB_ROOT", "").strip()
    if configured:
        return Path(configured)

    packaged = Path(__file__).resolve().parents[1] / "web_dist"
    if (packaged / "index.html").is_file():
        return packaged

    editable = Path(__file__).resolve().parents[3] / "apps" / "web" / "dist"
    if (editable / "index.html").is_file():
        return editable

    cwd_dist = Path.cwd() / "apps" / "web" / "dist"
    if (cwd_dist / "index.html").is_file():
        return cwd_dist

    return UI_STATIC_DIR.parent


WEB_ROOT = resolve_web_root()
_explicit_web_root = bool(os.getenv("ACCELERATOR_WEB_ROOT", "").strip())
if _explicit_web_root and (WEB_ROOT / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=WEB_ROOT / "assets"), name="assets")
elif UI_STATIC_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=UI_STATIC_DIR), name="assets")

_ui_router = create_ui_router(
    get_run_service=run_service,
    notify_worker=notify_worker,
    get_target_registry=target_registry,
    dispatch_github=deploy.deploy_with_github,
    dispatch_gitlab=deploy.deploy_with_gitlab,
)
if _explicit_web_root and (WEB_ROOT / "index.html").is_file():

    @app.get("/", response_class=HTMLResponse)
    def analyst_app() -> HTMLResponse:
        return HTMLResponse(
            (WEB_ROOT / "index.html").read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store"},
        )

app.include_router(_ui_router)
