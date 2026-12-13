"""Server-mode caller authentication and the route authorization policy.

``ACCELERATOR_MODE=server`` authenticates every non-public route with a bearer token:

* an OpenID Connect access token (Microsoft Entra ID or any OIDC provider), validated
  against the issuer's JWKS for signature, ``iss``, ``aud``, ``exp`` and ``nbf``; its app
  roles map to the accelerator roles ``reader``, ``operator`` and ``admin``; or
* the static ``ACCELERATOR_API_TOKEN``, accepted only as a break-glass administrator when
  ``ACCELERATOR_ALLOW_STATIC_TOKEN`` is true (the default only while OIDC is unconfigured).

Every route of the application must appear in :data:`ROUTE_POLICIES` (or
:data:`ENDPOINT_POLICIES`); ``tests/test_identity.py`` enforces that, and the middleware
refuses a route without a policy.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any, Literal

import jwt
from starlette.routing import BaseRoute, Match, Mount
from starlette.types import Scope

from accelerator.runtime.principal import Principal, Role, static_token_principal
from accelerator.settings import Settings

logger = logging.getLogger(__name__)

Policy = Literal["public", "reader", "operator", "admin"]
KeyResolver = Callable[[str], Any]
JsonFetcher = Callable[[str], Mapping[str, object]]

CLOCK_SKEW_SECONDS = 60
JWKS_TIMEOUT_SECONDS = 5.0
JWKS_CACHE_SECONDS = 3600
FORBIDDEN_DETAIL = "You do not have permission to perform this action"
_ENTRA_V2_ISSUER = re.compile(r"^https://login\.microsoftonline\.com/([^/]+)/v2\.0/?$")
_ENTRA_V1_ISSUER = re.compile(r"^https://sts\.windows\.net/([^/]+)/?$")
_MAX_DISCOVERY_BYTES = 256 * 1024


class AuthenticationError(Exception):
    """The caller supplied no credential or an invalid one (HTTP 401)."""


class AuthenticationUnavailableError(Exception):
    """Authentication is not configured or the identity provider is unreachable (HTTP 503)."""


# ---------------------------------------------------------------------------------------
# Route policy. Reader = read runs, results, and exports; Operator = create or change runs,
# uploads, previews, generation, publication, and deployment dispatch; Admin = /api/admin,
# /ui/admin, feature flags, pricing, and the audit log. Roles are hierarchical.
# ---------------------------------------------------------------------------------------
ROUTE_POLICIES: dict[tuple[str, str], Policy] = {
    # Probes, API documentation, and static assets carry no run data.
    ("GET", "/health"): "public",
    ("GET", "/livez"): "public",
    ("GET", "/readyz"): "public",
    ("GET", "/openapi.json"): "public",
    ("GET", "/docs"): "public",
    ("GET", "/docs/oauth2-redirect"): "public",
    ("GET", "/redoc"): "public",
    ("MOUNT", "/assets"): "public",
    ("GET", "/metrics"): "reader",
    # Catalog and session metadata.
    ("GET", "/api/session"): "reader",
    ("GET", "/api/graph/schema"): "reader",
    ("GET", "/api/registry"): "reader",
    ("GET", "/api/sources"): "reader",
    ("GET", "/api/plugins"): "reader",
    ("GET", "/api/targets"): "reader",
    ("GET", "/api/targets/{platform_id}"): "reader",
    # Administration.
    ("GET", "/api/admin/pricing"): "admin",
    ("PUT", "/api/admin/pricing"): "admin",
    ("DELETE", "/api/admin/pricing"): "admin",
    ("GET", "/api/admin/audit"): "admin",
    # Intake, previews, and snapshots.
    ("GET", "/api/intake/preview"): "operator",
    ("POST", "/api/intake/upload"): "operator",
    ("POST", "/api/assessment/upload"): "operator",
    ("POST", "/api/snapshots/browse-folder"): "operator",
    ("POST", "/api/snapshots/local"): "operator",
    ("POST", "/api/snapshots/upload"): "operator",
    # Runs.
    ("GET", "/api/runs"): "reader",
    ("POST", "/api/runs"): "operator",
    ("GET", "/api/runs/{identity}"): "reader",
    ("GET", "/api/runs/{identity}/status"): "reader",
    ("POST", "/api/runs/{identity}/cancel"): "operator",
    ("GET", "/api/runs/{identity}/capacity"): "reader",
    ("PUT", "/api/runs/{identity}/capacity"): "operator",
    ("GET", "/api/runs/{identity}/capacity/export"): "reader",
    ("GET", "/api/runs/{identity}/source-capacity"): "reader",
    ("GET", "/api/runs/{identity}/source-capacity/invalid-rows.csv"): "reader",
    ("GET", "/api/runs/{identity}/export"): "reader",
    ("GET", "/api/runs/{identity}/offline-dashboard"): "reader",
    ("GET", "/api/runs/{identity}/evidence"): "reader",
    ("GET", "/api/runs/{identity}/candidates"): "reader",
    ("GET", "/api/runs/{identity}/bundle"): "reader",
    ("GET", "/api/runs/{identity}/workflows/{workflow_index}/candidates"): "reader",
    ("GET", "/api/runs/{identity}/neutral-assessment"): "reader",
    ("POST", "/api/runs/{identity}/neutral-assessment"): "operator",
    ("GET", "/api/runs/{identity}/targets/{platform_id}/evaluate"): "reader",
    ("POST", "/api/runs/{identity}/targets/{platform_id}/evaluate"): "operator",
    ("POST", "/api/runs/{identity}/targets/{platform_id}/generate"): "operator",
    ("GET", "/api/runs/{identity}/targets/{platform_id}/capacity"): "reader",
    # Generation, publication, and deployment.
    ("GET", "/api/runs/{identity}/jobs"): "reader",
    ("POST", "/api/runs/{identity}/jobs"): "operator",
    ("POST", "/api/runs/{identity}/jobs/{job_id}/cancel"): "operator",
    ("POST", "/api/runs/{identity}/generate"): "operator",
    ("POST", "/api/runs/{identity}/previews"): "operator",
    ("POST", "/api/runs/{identity}/publications"): "operator",
    ("GET", "/api/runs/{identity}/publications/{digest}"): "reader",
    ("GET", "/api/runs/{identity}/publications/{digest}/download"): "reader",
    ("POST", "/api/runs/{identity}/dry-run"): "operator",
    ("POST", "/api/runs/{identity}/deploy/github"): "operator",
    ("POST", "/api/runs/{identity}/deploy/gitlab"): "operator",
    # Server-rendered UI.
    ("GET", "/"): "reader",
    ("GET", "/ui/admin/features"): "admin",
    ("POST", "/ui/admin/features"): "admin",
    ("POST", "/ui/admin/pricing"): "admin",
    ("POST", "/ui/admin/pricing/reset"): "admin",
    ("GET", "/ui/intake"): "reader",
    ("POST", "/ui/intake/local"): "operator",
    ("POST", "/ui/intake/upload"): "operator",
    ("POST", "/ui/intake/sharepoint"): "operator",
    ("POST", "/ui/runs/start"): "operator",
    ("GET", "/ui/runs/{identity}/progress"): "reader",
    ("POST", "/ui/runs/{identity}/cancel"): "operator",
    ("GET", "/ui/runs/{identity}/workflows/{workflow_index}/drawer"): "reader",
    ("GET", "/ui/portfolio"): "reader",
    ("GET", "/ui/plan"): "reader",
    ("GET", "/ui/workflows"): "reader",
    ("GET", "/ui/technical"): "reader",
    ("GET", "/ui/capacity"): "reader",
    ("POST", "/ui/capacity"): "operator",
    ("GET", "/ui/deployment"): "reader",
    ("POST", "/ui/deployment/preview"): "operator",
    ("POST", "/ui/deployment/dry-run"): "operator",
    ("POST", "/ui/deployment/dispatch"): "operator",
}
# Endpoints that share a path with another route but need their own policy.
ENDPOINT_POLICIES: dict[str, Policy] = {
    # The optional static analyst-app shell (ACCELERATOR_WEB_ROOT) renders no run data.
    "analyst_app": "public",
}
_PROTECTED_PREFIXES = ("/api/", "/ui/")


def iter_routes(routes: Iterable[BaseRoute]) -> Iterator[BaseRoute]:
    """Yield every concrete route, descending into routers added with ``include_router``.

    Recent FastAPI versions keep an included router as one lazy branch instead of copying
    its routes. Its routes are matched here directly, which is only correct without a
    prefix, so a prefixed inclusion is refused rather than silently left unclassified.
    """
    for route in routes:
        nested = getattr(route, "original_router", None)
        if nested is None or not hasattr(nested, "routes"):
            yield route
            continue
        if getattr(getattr(route, "include_context", None), "prefix", ""):
            raise ValueError("Route policy does not support routers included with a prefix")
        yield from iter_routes(nested.routes)


def match_route(
    routes: Iterable[BaseRoute], scope: Scope
) -> tuple[BaseRoute | None, dict[str, Any]]:
    """Return the route that will serve ``scope`` and its path parameters."""
    for route in iter_routes(routes):
        match, child = route.matches(scope)
        if match == Match.FULL:
            return route, dict(child.get("path_params", {}))
    return None, {}


def route_policy(route: BaseRoute, method: str) -> Policy | None:
    """Look up the policy of one route and HTTP method; ``None`` means unclassified."""
    name = getattr(route, "name", None)
    if isinstance(name, str) and name in ENDPOINT_POLICIES:
        return ENDPOINT_POLICIES[name]
    path = getattr(route, "path", "")
    if isinstance(route, Mount):
        return ROUTE_POLICIES.get(("MOUNT", path))
    return ROUTE_POLICIES.get(("GET" if method == "HEAD" else method, path))


def request_policy(route: BaseRoute | None, method: str, path: str) -> Policy | None:
    """Policy for a request; unmatched paths keep the historical prefix protection."""
    if route is None:
        return "reader" if path.startswith(_PROTECTED_PREFIXES) or path == "/metrics" else "public"
    return route_policy(route, method)


# ---------------------------------------------------------------------------------------
# OIDC token validation.
# ---------------------------------------------------------------------------------------
def _fetch_json(url: str) -> Mapping[str, object]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    # The issuer is validated as https:// in Settings.
    with urllib.request.urlopen(request, timeout=JWKS_TIMEOUT_SECONDS) as response:
        payload = json.loads(response.read(_MAX_DISCOVERY_BYTES))
    if not isinstance(payload, dict):
        raise ValueError("OpenID discovery document is not a JSON object")
    return payload


def jwks_url_for(settings: Settings, fetch_json: JsonFetcher = _fetch_json) -> str:
    """Resolve the signing-key endpoint: explicit, Entra-derived, or from OIDC discovery."""
    if settings.oidc_jwks_url:
        return settings.oidc_jwks_url
    issuer = settings.oidc_issuer or ""
    if match := _ENTRA_V2_ISSUER.match(issuer):
        return f"https://login.microsoftonline.com/{match.group(1)}/discovery/v2.0/keys"
    if match := _ENTRA_V1_ISSUER.match(issuer):
        return f"https://login.microsoftonline.com/{match.group(1)}/discovery/keys"
    document = fetch_json(issuer.rstrip("/") + "/.well-known/openid-configuration")
    jwks_uri = document.get("jwks_uri")
    if not isinstance(jwks_uri, str) or not jwks_uri.casefold().startswith("https://"):
        raise ValueError("OpenID discovery document has no https jwks_uri")
    return jwks_uri


def _claim(claims: Mapping[str, object], path: str) -> object:
    """Read a claim, following dots into nested objects (e.g. ``realm_access.roles``)."""
    value: object = claims
    for part in path.split("."):
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def _text_claim(claims: Mapping[str, object], *names: str) -> str | None:
    for name in names:
        value = claims.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


class OidcValidator:
    """Validate bearer tokens from one issuer; signing keys are fetched lazily and cached."""

    def __init__(self, settings: Settings, key_resolver: KeyResolver | None = None) -> None:
        if not settings.oidc_issuer or not settings.oidc_audiences:
            raise ValueError("OIDC issuer and audience are required")
        self._settings = settings
        self._issuer = settings.oidc_issuer
        self._resolver = key_resolver
        self._lock = threading.Lock()
        self._role_map: dict[str, Role] = {
            settings.oidc_reader_role: "reader",
            settings.oidc_operator_role: "operator",
            settings.oidc_admin_role: "admin",
        }

    def _signing_key(self, token: str) -> Any:
        if self._resolver is None:
            with self._lock:
                if self._resolver is None:
                    client = jwt.PyJWKClient(
                        jwks_url_for(self._settings),
                        cache_keys=True,
                        lifespan=JWKS_CACHE_SECONDS,
                        timeout=JWKS_TIMEOUT_SECONDS,
                    )
                    self._resolver = lambda value: client.get_signing_key_from_jwt(value).key
        return self._resolver(token)

    def authenticate(self, token: str) -> Principal:
        settings = self._settings
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as error:
            raise AuthenticationError("Malformed bearer token") from error
        if header.get("alg") not in settings.oidc_allowed_algs:
            raise AuthenticationError("Bearer token algorithm is not allowed")
        try:
            key = self._signing_key(token)
        except jwt.PyJWKClientConnectionError as error:
            logger.error("Identity provider signing keys are unavailable: %s", error)
            raise AuthenticationUnavailableError("Identity provider is unavailable") from error
        except jwt.PyJWTError as error:
            raise AuthenticationError("Bearer token signing key is unknown") from error
        except (OSError, ValueError) as error:
            logger.error("OpenID discovery failed: %s", error)
            raise AuthenticationUnavailableError("Identity provider is unavailable") from error
        try:
            claims: dict[str, object] = jwt.decode(
                token,
                key,
                algorithms=list(settings.oidc_allowed_algs),
                audience=list(settings.oidc_audiences),
                issuer=self._issuer,
                leeway=CLOCK_SKEW_SECONDS,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as error:
            raise AuthenticationError(f"Bearer token is invalid: {type(error).__name__}") from error
        subject = _text_claim(claims, "oid", "sub")
        if subject is None:
            raise AuthenticationError("Bearer token has no subject")
        raw_roles = _claim(claims, settings.oidc_role_claim)
        if isinstance(raw_roles, str):
            role_values: list[str] = raw_roles.split()
        elif isinstance(raw_roles, list):
            role_values = [value for value in raw_roles if isinstance(value, str)]
        else:
            role_values = []
        roles = frozenset(
            self._role_map[value] for value in role_values if value in self._role_map
        )
        return Principal(
            subject=subject,
            tenant=_text_claim(claims, "tid"),
            display_name=_text_claim(claims, "name", "preferred_username", "upn"),
            roles=roles,
            auth_method="oidc",
        )


_validators: dict[tuple[object, ...], OidcValidator] = {}
_validators_lock = threading.Lock()
_key_resolver_override: KeyResolver | None = None


def configure_key_resolver(resolver: KeyResolver | None) -> None:
    """Replace JWKS fetching (tests, or hosts that pin keys); ``None`` restores the default."""
    global _key_resolver_override
    with _validators_lock:
        _key_resolver_override = resolver
        _validators.clear()


def validator_for(settings: Settings) -> OidcValidator:
    """Return the cached validator for the current OIDC settings."""
    key = (
        settings.oidc_issuer,
        settings.oidc_audiences,
        settings.oidc_jwks_url,
        settings.oidc_allowed_algs,
        settings.oidc_role_claim,
        settings.oidc_reader_role,
        settings.oidc_operator_role,
        settings.oidc_admin_role,
    )
    with _validators_lock:
        validator = _validators.get(key)
        if validator is None:
            validator = OidcValidator(settings, _key_resolver_override)
            _validators[key] = validator
        return validator


def authenticate_request(settings: Settings, authorization: str) -> Principal:
    """Authenticate a server-mode ``Authorization`` header value."""
    if not settings.oidc_configured and not settings.static_token_enabled:
        raise AuthenticationUnavailableError("Server API authentication is not configured")
    scheme, _, supplied = authorization.partition(" ")
    supplied = supplied.strip()
    if scheme.casefold() != "bearer" or not supplied:
        raise AuthenticationError("Bearer token is required")
    expected = settings.api_bearer_token or ""
    if settings.static_token_enabled and secrets.compare_digest(
        supplied.encode(), expected.encode()
    ):
        return static_token_principal()
    if settings.oidc_configured:
        return validator_for(settings).authenticate(supplied)
    raise AuthenticationError("Bearer token is required")


def authentication_warnings(settings: Settings) -> list[str]:
    """Startup warnings about weak or missing server-mode authentication."""
    if settings.deployment_mode != "server":
        return []
    warnings: list[str] = []
    if settings.static_token_enabled:
        warnings.append(
            "ACCELERATOR_API_TOKEN is accepted as a break-glass administrator identity; "
            "configure ACCELERATOR_OIDC_ISSUER and ACCELERATOR_OIDC_AUDIENCE for per-user "
            "identity and set ACCELERATOR_ALLOW_STATIC_TOKEN=false"
        )
    if not settings.oidc_configured and not settings.static_token_enabled:
        warnings.append(
            "Server mode has no authentication configured; every protected route returns 503"
        )
    return warnings
