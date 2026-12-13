"""Server-mode identity: OIDC bearer validation, route authorization, and run ownership."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from starlette.routing import Mount

from accelerator.runtime.runs import RunService
from accelerator.server import auth
from accelerator.server.api import app
from accelerator.settings import Settings, configure_logging

SAMPLE = Path(__file__).parents[1] / "alteryx-workflows" / "sample_alteryx_workflow.yxmd"
ISSUER = "https://login.microsoftonline.com/tenant-a/v2.0"
AUDIENCE = "api://fabric-etl-accelerator"
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
READER = "Accelerator.Reader"
OPERATOR = "Accelerator.Operator"
ADMIN = "Accelerator.Admin"


def _token(key: Any = SIGNING_KEY, algorithm: str = "RS256", **claims: object) -> str:
    now = int(time.time())
    payload: dict[str, object] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "nbf": now - 5,
        "exp": now + 600,
        "oid": "user-a",
        "sub": "pairwise-a",
        "tid": "tenant-a",
        "name": "User A",
        "roles": [OPERATOR],
    }
    payload.update(claims)
    return jwt.encode(
        {name: value for name, value in payload.items() if value is not None},
        key,
        algorithm=algorithm,
        headers={"kid": "test-key"},
    )


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _as(oid: str, *roles: str, tenant: str = "tenant-a") -> dict[str, str]:
    return _auth(_token(oid=oid, tid=tenant, roles=list(roles)))


@pytest.fixture
def oidc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ACCELERATOR_MODE", "server")
    monkeypatch.setenv("ACCELERATOR_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("ACCELERATOR_OIDC_AUDIENCE", AUDIENCE)
    for name in ("ACCELERATOR_API_TOKEN", "ACCELERATOR_ALLOW_STATIC_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    auth.configure_key_resolver(lambda _token: SIGNING_KEY.public_key())
    yield
    auth.configure_key_resolver(None)


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RunService]:
    with RunService(tmp_path / "state") as run_service:
        monkeypatch.setattr(app.state, "run_service", run_service, raising=False)
        yield run_service


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, base_url="http://localhost")


def test_every_route_has_an_authorization_policy() -> None:
    unclassified: list[str] = []
    classified: set[tuple[str, str]] = set()
    for route in auth.iter_routes(app.routes):
        path = getattr(route, "path", "")
        if isinstance(route, Mount):
            methods = ["MOUNT"]
        else:
            methods = sorted(set(getattr(route, "methods", None) or ()) - {"HEAD"})
        for method in methods:
            if auth.route_policy(route, method) is None:
                unclassified.append(f"{method} {path}")
            classified.add((method, path))
    assert unclassified == []
    assert set(auth.ROUTE_POLICIES) - classified == set(), "stale route policy entries"


@pytest.mark.usefixtures("oidc", "service")
def test_roles_gate_reader_operator_and_admin_routes(client: TestClient) -> None:
    assert client.get("/health").status_code == 200
    assert client.get("/api/runs").status_code == 401

    reader = _as("user-r", READER)
    assert client.get("/api/runs", headers=reader).status_code == 200
    denied = client.post("/api/runs", json={"snapshot_id": "a" * 64}, headers=reader)
    assert (denied.status_code, denied.text) == (403, auth.FORBIDDEN_DETAIL)
    assert client.post("/api/snapshots/upload", headers=reader).status_code == 403

    operator = _as("user-o", OPERATOR)
    assert client.get("/api/runs", headers=operator).status_code == 200
    assert client.post("/api/runs/" + "0" * 32 + "/cancel", headers=operator).status_code == 404
    for path in ("/api/admin/audit", "/api/admin/pricing", "/ui/admin/features"):
        assert client.get(path, headers=operator).status_code == 403
    assert client.post("/ui/admin/pricing/reset", headers=operator).status_code == 403

    admin = _as("user-x", ADMIN)
    assert client.get("/api/admin/audit", headers=admin).status_code == 200
    assert client.get("/ui/admin/features", headers=admin).status_code == 200

    assert client.get("/api/runs", headers=_as("user-n")).status_code == 403


@pytest.mark.usefixtures("oidc", "service")
@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: _token(exp=int(time.time()) - 3600), id="expired"),
        pytest.param(lambda: _token(nbf=int(time.time()) + 3600), id="not-yet-valid"),
        pytest.param(lambda: _token(aud="api://someone-else"), id="wrong-audience"),
        pytest.param(lambda: _token(iss="https://evil.example/v2.0"), id="wrong-issuer"),
        pytest.param(lambda: _token(exp=None), id="no-expiry"),
        pytest.param(lambda: _token(key=OTHER_KEY), id="wrong-signature"),
        pytest.param(lambda: _token(oid=None, sub=None), id="no-subject"),
        pytest.param(lambda: _token(key="s" * 32, algorithm="HS256"), id="symmetric-alg"),
        pytest.param(lambda: _token(key=None, algorithm="none"), id="unsigned"),
        pytest.param(lambda: "not-a-jwt", id="malformed"),
    ],
)
def test_invalid_bearer_tokens_are_rejected(client: TestClient, token: Any) -> None:
    response = client.get("/api/runs", headers=_auth(token()))
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.usefixtures("oidc", "service")
def test_unreachable_signing_keys_fail_closed_with_503(client: TestClient) -> None:
    def unreachable(_token: str) -> Any:
        raise jwt.PyJWKClientConnectionError("connection refused")

    auth.configure_key_resolver(unreachable)
    assert client.get("/api/runs", headers=_as("user-a", READER)).status_code == 503


@pytest.mark.usefixtures("oidc", "service")
def test_static_token_is_break_glass_admin_only_when_allowed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    static = _auth("static-break-glass-token")
    monkeypatch.setenv("ACCELERATOR_API_TOKEN", "static-break-glass-token")
    assert client.get("/api/admin/audit", headers=static).status_code == 401

    monkeypatch.setenv("ACCELERATOR_ALLOW_STATIC_TOKEN", "true")
    assert client.get("/api/admin/audit", headers=static).status_code == 200
    assert auth.authentication_warnings(Settings.from_environment())


@pytest.mark.usefixtures("oidc")
def test_runs_are_owned_by_their_creator_within_a_tenant(
    client: TestClient, service: RunService
) -> None:
    snapshot_id = service.preview(SAMPLE).snapshot_id
    owner = _as("user-a", OPERATOR)
    created = client.post("/api/runs", json={"snapshot_id": snapshot_id}, headers=owner)
    assert created.status_code == 202
    run_id = created.json()["id"]
    legacy = service.create_run(snapshot_id)
    with service._connection() as connection:
        connection.execute("UPDATE runs SET owner_subject='legacy' WHERE id=?", (legacy.id,))
        stored = connection.execute(
            "SELECT owner_subject, tenant_id FROM runs WHERE id=?", (run_id,)
        ).fetchone()
    assert (stored["owner_subject"], stored["tenant_id"]) == ("user-a", "tenant-a")
    assert [
        event.actor
        for event in service.audit_events().events
        if (event.action, event.run_id) == ("run.create", run_id)
    ] == ["user-a"]

    def visible(headers: Mapping[str, str]) -> set[str]:
        listing = client.get("/api/runs", headers=headers).json()
        assert listing["total"] == len(listing["runs"])
        return {run["id"] for run in listing["runs"]}

    assert visible(owner) == {run_id}
    assert client.get(f"/api/runs/{run_id}", headers=owner).status_code == 200
    assert client.get(f"/api/runs/{legacy.id}", headers=owner).status_code == 404

    other = _as("user-b", OPERATOR, READER)
    assert visible(other) == set()
    for method, path in (
        ("GET", f"/api/runs/{run_id}"),
        ("GET", f"/api/runs/{run_id}/status"),
        ("GET", f"/api/runs/{run_id}/jobs"),
        ("POST", f"/api/runs/{run_id}/cancel"),
        ("POST", f"/api/runs/{run_id}/jobs/{'0' * 32}/cancel"),
        ("GET", f"/ui/runs/{run_id}/progress"),
        ("POST", f"/ui/runs/{run_id}/cancel"),
    ):
        response = client.request(method, path, headers=other)
        assert (method, path, response.status_code) == (method, path, 404)
    home = client.get("/", params={"run_id": run_id}, headers=other)
    assert home.status_code == 200
    assert run_id not in home.text
    assert service.get_run(run_id).status == "queued"

    admin = _as("admin-a", ADMIN)
    assert visible(admin) == {run_id, legacy.id}
    assert client.get(f"/api/runs/{legacy.id}", headers=admin).status_code == 200

    foreign_admin = _as("admin-b", ADMIN, tenant="tenant-b")
    assert visible(foreign_admin) == {legacy.id}
    assert client.get(f"/api/runs/{run_id}", headers=foreign_admin).status_code == 404

    cancelled = client.post(f"/api/runs/{run_id}/cancel", headers=owner)
    assert cancelled.json()["status"] == "cancelled"


@pytest.mark.usefixtures("oidc")
def test_request_logs_carry_the_authenticated_subject(
    client: TestClient, service: RunService, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot_id = service.preview(SAMPLE).snapshot_id
    configure_logging(Settings(log_format="json"))
    try:
        capsys.readouterr()
        created = client.post(
            "/api/runs", json={"snapshot_id": snapshot_id}, headers=_as("user-a", OPERATOR)
        )
        records = [
            json.loads(line)
            for line in capsys.readouterr().err.splitlines()
            if line.startswith("{")
        ]
    finally:
        configure_logging(Settings())
    queued = next(r for r in records if str(r["message"]).startswith("Run "))
    assert (queued["user"], created.json()["id"] in queued["message"]) == ("user-a", True)


def test_local_mode_is_unfiltered_and_records_the_local_actor(
    client: TestClient, service: RunService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ACCELERATOR_MODE", raising=False)
    snapshot_id = service.preview(SAMPLE).snapshot_id
    legacy = service.create_run(snapshot_id)
    with service._connection() as connection:
        connection.execute("UPDATE runs SET owner_subject='legacy' WHERE id=?", (legacy.id,))
    csrf = {"x-accelerator-token": app.state.csrf_token}
    created = client.post("/api/runs", json={"snapshot_id": snapshot_id}, headers=csrf)
    assert created.status_code == 202
    listing = client.get("/api/runs").json()
    assert {run["id"] for run in listing["runs"]} == {legacy.id, created.json()["id"]}
    assert {event.actor for event in service.audit_events().events} == {"local"}


def test_oidc_settings_are_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    base = {"ACCELERATOR_OIDC_ISSUER": ISSUER, "ACCELERATOR_OIDC_AUDIENCE": AUDIENCE}
    settings = Settings.from_environment(base)
    assert settings.oidc_configured
    assert settings.oidc_allowed_algs == ("RS256",)
    assert not settings.allow_static_token
    assert Settings.from_environment({}).allow_static_token
    for invalid in (
        {"ACCELERATOR_OIDC_ISSUER": ISSUER},
        {**base, "ACCELERATOR_OIDC_ISSUER": "http://login.example/v2.0"},
        {**base, "ACCELERATOR_OIDC_ALLOWED_ALGS": "RS256,HS256"},
        {**base, "ACCELERATOR_OIDC_JWKS_URL": "http://keys.example"},
    ):
        with pytest.raises(ValueError):
            Settings.from_environment(invalid)

    monkeypatch.setenv("ACCELERATOR_MODE", "server")
    monkeypatch.setenv("ACCELERATOR_OIDC_ISSUER", ISSUER)
    monkeypatch.delenv("ACCELERATOR_OIDC_AUDIENCE", raising=False)
    response = TestClient(app, base_url="http://localhost").get("/api/runs")
    assert response.status_code == 503


def test_jwks_url_is_explicit_entra_derived_or_discovered() -> None:
    def settings(issuer: str, jwks: str | None = None) -> Settings:
        return Settings(oidc_issuer=issuer, oidc_audiences=(AUDIENCE,), oidc_jwks_url=jwks)

    assert (
        auth.jwks_url_for(settings(ISSUER))
        == "https://login.microsoftonline.com/tenant-a/discovery/v2.0/keys"
    )
    assert (
        auth.jwks_url_for(settings("https://sts.windows.net/tenant-a/"))
        == "https://login.microsoftonline.com/tenant-a/discovery/keys"
    )
    assert auth.jwks_url_for(settings(ISSUER, "https://keys.example/jwks")) == (
        "https://keys.example/jwks"
    )
    requested: list[str] = []

    def discovery(url: str) -> Mapping[str, object]:
        requested.append(url)
        return {"jwks_uri": "https://idp.example/keys"}

    generic = settings("https://idp.example/realms/etl/")
    assert auth.jwks_url_for(generic, discovery) == "https://idp.example/keys"
    assert requested == ["https://idp.example/realms/etl/.well-known/openid-configuration"]
    with pytest.raises(ValueError):
        auth.jwks_url_for(generic, lambda _url: {"jwks_uri": "http://idp.example/keys"})


def test_default_key_resolver_uses_a_cached_bounded_jwks_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[tuple[str, dict[str, object]]] = []

    class FakeJwksClient:
        def __init__(self, uri: str, **options: object) -> None:
            created.append((uri, options))

        def get_signing_key_from_jwt(self, _token: str) -> Any:
            return type("SigningKey", (), {"key": SIGNING_KEY.public_key()})()

    monkeypatch.setattr(jwt, "PyJWKClient", FakeJwksClient)
    validator = auth.OidcValidator(
        Settings(
            oidc_issuer=ISSUER,
            oidc_audiences=(AUDIENCE,),
            oidc_role_claim="realm_access.roles",
            oidc_admin_role="etl-admin",
        )
    )
    principal = validator.authenticate(
        _token(oid=None, tid=None, roles=None, realm_access={"roles": ["etl-admin"]})
    )
    validator.authenticate(_token())

    assert (principal.subject, principal.tenant, principal.roles) == (
        "pairwise-a",
        None,
        frozenset({"admin"}),
    )
    assert principal.display_name == "User A"
    assert created == [
        (
            "https://login.microsoftonline.com/tenant-a/discovery/v2.0/keys",
            {"cache_keys": True, "lifespan": auth.JWKS_CACHE_SECONDS, "timeout": 5.0},
        )
    ]
