"""The caller identity bound to a request, and the run-ownership scope it implies.

Local and desktop modes bind a fixed principal with every role, so they behave exactly as
before. Server mode binds the authenticated caller (or an anonymous principal with no roles
for public routes), and run reads are filtered by the scope that principal implies. Work
executed outside a request (the background worker, the CLI) has no principal and is not
filtered.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

Role = Literal["reader", "operator", "admin"]
AuthMethod = Literal["local", "desktop", "oidc", "static_token", "anonymous"]
ALL_ROLES: frozenset[Role] = frozenset({"reader", "operator", "admin"})
_ROLE_RANK: dict[Role, int] = {"reader": 1, "operator": 2, "admin": 3}
STATIC_TOKEN_SUBJECT = "server-token"
_ENFORCED_METHODS: frozenset[AuthMethod] = frozenset({"oidc", "static_token", "anonymous"})


@dataclass(frozen=True, slots=True)
class RunScope:
    """Which runs a caller may see.

    Administrators see every run in their tenant plus unowned rows (``tenant_id`` NULL:
    legacy runs from before ownership existed, and runs created in local or desktop mode or
    with the break-glass token). An administrator without a tenant (break-glass token, or a
    single-tenant OIDC issuer that emits no ``tid``) sees every run. Everyone else sees only
    runs they own in their own tenant.
    """

    subject: str
    tenant: str | None
    admin: bool
    deny_all: bool = False

    @property
    def unrestricted(self) -> bool:
        return not self.deny_all and self.admin and self.tenant is None

    def sql(self, alias: str = "r") -> tuple[str, tuple[object, ...]]:
        """Return a WHERE fragment and its parameters for the ``runs`` table alias."""
        if self.deny_all:
            return "1=0", ()
        if self.admin:
            if self.tenant is None:
                return "1=1", ()
            return f"({alias}.tenant_id IS NULL OR {alias}.tenant_id = ?)", (self.tenant,)
        return (
            f"({alias}.owner_subject = ? AND {alias}.tenant_id IS ?)",
            (self.subject, self.tenant),
        )


@dataclass(frozen=True, slots=True)
class Principal:
    """One caller: who they are, where they belong, and what they may do."""

    subject: str
    tenant: str | None
    display_name: str | None
    roles: frozenset[Role]
    auth_method: AuthMethod

    def has_role(self, required: Role) -> bool:
        """Roles are hierarchical: admin implies operator, which implies reader."""
        needed = _ROLE_RANK[required]
        return any(_ROLE_RANK[role] >= needed for role in self.roles)

    @property
    def is_admin(self) -> bool:
        return self.has_role("admin")

    @property
    def authenticated(self) -> bool:
        return self.auth_method != "anonymous"

    def run_scope(self) -> RunScope | None:
        """The ownership filter for this caller, or ``None`` when runs are not filtered."""
        if self.auth_method not in _ENFORCED_METHODS:
            return None
        if self.auth_method == "anonymous":
            return RunScope(self.subject, None, admin=False, deny_all=True)
        return RunScope(self.subject, self.tenant, admin=self.is_admin)


ANONYMOUS = Principal("anonymous", None, None, frozenset(), "anonymous")
_PRINCIPAL: ContextVar[Principal | None] = ContextVar("accelerator_principal", default=None)


def local_principal(mode: Literal["local", "desktop"] = "local") -> Principal:
    """The single trusted user of a local or desktop installation."""
    return Principal(mode, None, None, ALL_ROLES, mode)


def static_token_principal() -> Principal:
    """The break-glass administrator authenticated by ``ACCELERATOR_API_TOKEN``."""
    return Principal(STATIC_TOKEN_SUBJECT, None, None, ALL_ROLES, "static_token")


def current_principal() -> Principal | None:
    """Return the principal bound to the current request, if any."""
    return _PRINCIPAL.get()


@contextmanager
def bind_principal(principal: Principal) -> Iterator[None]:
    """Bind ``principal`` for the duration of a request (copied into worker threads)."""
    token = _PRINCIPAL.set(principal)
    try:
        yield
    finally:
        _PRINCIPAL.reset(token)
