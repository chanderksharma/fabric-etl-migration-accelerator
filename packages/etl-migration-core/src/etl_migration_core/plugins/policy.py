"""Plugin trust policy: allowlist v2, deployment mode, SPI handshake, and fingerprints.

Plugins are ordinary Python code imported into the host process. They run with the full
privileges of the accelerator, so this policy decides *whether* a distribution is imported
at all; it is not a sandbox.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from etl_migration_core.contracts.compat import BASELINE_SPI_VERSION, spi_incompatibility
from etl_migration_core.contracts.spi import IR_SPI_VERSION

PLUGIN_ALLOWLIST_ENV = "ACCELERATOR_PLUGIN_ALLOWLIST"
PLUGIN_MODE_ENV = "ACCELERATOR_MODE"

PluginMode = Literal["local", "desktop", "server"]
_MODES: frozenset[str] = frozenset({"local", "desktop", "server"})

BUILTIN_DISTRIBUTIONS: frozenset[str] = frozenset(
    {
        "etl-migration-core",
        "etl-portfolio-assessment",
        "etl-pricing-org",
        "etl-source-databricks",
        "etl-target-fabric",
        "fabric-etl-migration-accelerator",
    }
)
"""First-party distributions shipped with the accelerator and trusted like built-ins."""

_ALLOWLIST_ENTRY = re.compile(
    r"^(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?)"
    r"(?:==(?P<version>[A-Za-z0-9][A-Za-z0-9.+!_-]{0,63}))?"
    r"(?:@sha256:(?P<sha256>[0-9A-Fa-f]{64}))?$"
)


class PluginTrustError(ValueError):
    """An entry point violates the plugin trust policy and must not run."""


def canonical_distribution_name(name: str | None) -> str:
    """Normalize a distribution name the way packaging tools compare them (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name or "").casefold()


def is_builtin_distribution(name: str | None) -> bool:
    """Return True for first-party distributions shipped with the accelerator."""
    return canonical_distribution_name(name) in BUILTIN_DISTRIBUTIONS


@dataclass(frozen=True, slots=True)
class AllowlistEntry:
    """One ``name[==version][@sha256:<hex>]`` allowlist token.

    ``name`` matches an entry-point name or a distribution name. ``version`` pins the exact
    installed distribution version. ``sha256`` pins the distribution content: either the
    SHA-256 of its installed ``RECORD`` file (whose listed file hashes are then verified) or
    the SHA-256 of the wheel it was installed from, when the installer recorded it (PEP 610).
    """

    raw: str
    name: str
    version: str | None = None
    sha256: str | None = None

    def matches(self, entry_point_name: str, distribution: str | None) -> bool:
        """Return True when this token names the entry point or its distribution."""
        if self.name == entry_point_name:
            return True
        return distribution is not None and (
            canonical_distribution_name(self.name) == canonical_distribution_name(distribution)
        )


def parse_allowlist_entry(token: str) -> AllowlistEntry:
    """Parse one allowlist token, raising ValueError for malformed syntax."""
    text = token.strip()
    match = _ALLOWLIST_ENTRY.fullmatch(text)
    if match is None:
        raise ValueError(
            f"invalid plugin allowlist entry {token!r}; expected "
            "name[==version][@sha256:<64 hex characters>]"
        )
    sha256 = match.group("sha256")
    return AllowlistEntry(
        raw=text,
        name=match.group("name"),
        version=match.group("version"),
        sha256=sha256.casefold() if sha256 else None,
    )


def parse_allowlist(tokens: Collection[str]) -> tuple[AllowlistEntry, ...]:
    """Parse every allowlist token; any malformed token fails the whole allowlist."""
    return tuple(parse_allowlist_entry(token) for token in tokens if token.strip())


def plugin_allowlist_from_environment(
    environ: Mapping[str, str] | None = None,
) -> frozenset[str] | None:
    """Return the approved allowlist tokens, or None when no allowlist is configured.

    Tokens use the v2 syntax ``name[==version][@sha256:<hex>]``; bare names keep working.
    A malformed token raises ValueError so a typo never silently widens the policy.
    """
    raw = (os.environ if environ is None else environ).get(PLUGIN_ALLOWLIST_ENV, "")
    names = frozenset(token.strip() for token in raw.split(",") if token.strip())
    try:
        parse_allowlist(names)
    except ValueError as error:
        raise ValueError(f"{PLUGIN_ALLOWLIST_ENV}: {error}") from error
    return names or None


def effective_plugin_allowlist(explicit: Collection[str] | None = None) -> Collection[str] | None:
    """Resolve which entry points may load: an explicit allowlist wins, else the process policy.

    The default registry factories use this so the operator's allowlist holds on every path
    that builds a registry, including library facades and stateless CLIs.
    """
    return explicit if explicit is not None else plugin_allowlist_from_environment()


def effective_plugin_mode(
    explicit: str | None = None, environ: Mapping[str, str] | None = None
) -> PluginMode:
    """Resolve the deployment mode that governs plugin trust.

    An explicit value wins; otherwise ``ACCELERATOR_MODE`` is read (``local`` when unset).
    An unrecognized value is treated as ``server`` so a misconfiguration fails closed.
    """
    raw = explicit
    if raw is None:
        raw = (os.environ if environ is None else environ).get(PLUGIN_MODE_ENV) or "local"
    mode = raw.strip().casefold()
    if mode not in _MODES:
        return "server"
    return mode  # type: ignore[return-value]


def require_compatible_spi(component: object, label: str) -> None:
    """Reject a component whose declared SPI version cannot run on this host.

    A missing ``spi_version`` means the 1.0 baseline, which every 1.x host accepts. A
    declared version must have the host's major version and a minor version no newer than
    the host's.
    """
    declared = getattr(component, "spi_version", None)
    version = BASELINE_SPI_VERSION if declared is None else declared
    if spi_incompatibility(version) is not None:
        raise ValueError(f"{label} SPI version {version!r} is incompatible with {IR_SPI_VERSION}")


def spi_policy_warnings(
    component: object, label: str, *, builtin: bool, mode: PluginMode
) -> tuple[str, ...]:
    """Apply the SPI handshake for an entry-point plugin and return non-fatal warnings.

    A declared version must be compatible. An undeclared version is accepted with a
    warning in local and desktop mode and rejected for non-built-in plugins in server mode.
    """
    require_compatible_spi(component, label)
    if getattr(component, "spi_version", None) is not None or builtin:
        return ()
    if mode == "server":
        raise PluginTrustError(
            f"{label} does not declare spi_version; server mode requires it for "
            "non-built-in plugins"
        )
    return (
        f"{label} does not declare spi_version; assuming SPI {BASELINE_SPI_VERSION}. "
        f"Declare spi_version = {IR_SPI_VERSION!r} (or the version you target).",
    )


@dataclass(frozen=True, slots=True)
class TrustDecision:
    """Whether to import one entry point: allow, skip (policy), or reject (violation)."""

    action: Literal["allow", "skip", "reject"]
    reason: str | None = None
    builtin: bool = False


class PluginTrustPolicy:
    """Decide which installed entry points may be imported.

    With an allowlist, only matching entry points load, and every matching token's version
    and hash pins must hold. Without one, every plugin loads in local and desktop mode,
    while server mode loads only first-party distributions (deny by default).
    """

    def __init__(self, allowlist: Collection[str] | None, mode: PluginMode) -> None:
        self.entries = None if allowlist is None else parse_allowlist(allowlist)
        self.mode = mode

    def decide(self, entry_point: object, entry_point_name: str) -> TrustDecision:
        distribution = getattr(entry_point, "dist", None)
        distribution_name = getattr(distribution, "name", None)
        builtin = is_builtin_distribution(distribution_name)
        if self.entries is None:
            if self.mode == "server" and not builtin:
                return TrustDecision(
                    "skip",
                    "server mode loads only built-in plugins unless they are allowlisted",
                    builtin,
                )
            return TrustDecision("allow", builtin=builtin)
        matching = [
            entry for entry in self.entries if entry.matches(entry_point_name, distribution_name)
        ]
        if not matching:
            return TrustDecision("skip", "not in the plugin allowlist", builtin)
        for entry in matching:
            problem = _pin_violation(entry, distribution)
            if problem is not None:
                return TrustDecision("reject", f"allowlist entry {entry.raw!r}: {problem}", builtin)
        return TrustDecision("allow", builtin=builtin)


def _pin_violation(entry: AllowlistEntry, distribution: Any) -> str | None:
    if entry.version is None and entry.sha256 is None:
        return None
    if distribution is None:
        return "the entry point has no installed distribution to verify"
    installed = getattr(distribution, "version", None)
    if entry.version is not None and installed != entry.version:
        return f"installed version {installed!r} does not match the pinned version"
    if entry.sha256 is not None:
        fingerprints, problem = _distribution_fingerprints(distribution)
        if entry.sha256 not in fingerprints:
            return problem or "distribution hash does not match the pinned sha256"
    return None


def distribution_fingerprints(distribution: Any) -> frozenset[str]:
    """Return the SHA-256 pins that identify an installed distribution.

    Operators compute the value to pin after installing the plugin, for example::

        from importlib.metadata import distribution
        sorted(distribution_fingerprints(distribution("my-plugin")))

    The set holds the SHA-256 of the installed ``RECORD`` file and, when the installer
    recorded it (PEP 610 ``direct_url.json``), the SHA-256 of the source wheel. It is
    empty when any installed file no longer matches its ``RECORD`` hash.
    """
    fingerprints, _problem = _distribution_fingerprints(distribution)
    return fingerprints


def _distribution_fingerprints(distribution: Any) -> tuple[frozenset[str], str | None]:
    """Verify installed files on every call: pins are checked when the plugin is imported."""
    record = _record_file(distribution)
    if record is None:
        return frozenset(_wheel_hashes(distribution)), None
    problem = _record_violation(distribution)
    if problem is not None:
        return frozenset(), problem
    try:
        digest = hashlib.sha256(record.read_bytes()).hexdigest()
    except OSError:
        return frozenset(), "the distribution RECORD file is unreadable"
    return frozenset({digest, *_wheel_hashes(distribution)}), None


def _record_file(distribution: Any) -> Any:
    for file in getattr(distribution, "files", None) or ():
        if file.name == "RECORD" and file.parent.name.endswith(".dist-info"):
            return file.locate()
    return None


def _record_violation(distribution: Any) -> str | None:
    """Verify every installed file against the hash its RECORD lists."""
    for file in getattr(distribution, "files", None) or ():
        recorded = getattr(file, "hash", None)
        if recorded is None or recorded.mode != "sha256":
            continue
        digest = hashlib.sha256()
        try:
            with Path(file.locate()).open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
        except OSError:
            return f"installed file {file} is missing or unreadable"
        actual = base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode("ascii")
        if actual != recorded.value:
            return f"installed file {file} does not match its RECORD hash"
    return None


def _wheel_hashes(distribution: Any) -> set[str]:
    try:
        raw = distribution.read_text("direct_url.json")
    except (OSError, ValueError):
        return set()
    if not raw:
        return set()
    try:
        archive = json.loads(raw).get("archive_info") or {}
    except (ValueError, AttributeError):
        return set()
    hashes: set[str] = set()
    declared = archive.get("hashes") or {}
    if isinstance(declared, dict) and isinstance(declared.get("sha256"), str):
        hashes.add(declared["sha256"].casefold())
    legacy = archive.get("hash")
    if isinstance(legacy, str) and legacy.startswith("sha256="):
        hashes.add(legacy.removeprefix("sha256=").casefold())
    return hashes
