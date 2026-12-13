"""The single entry-point loader used by the source, target, and pricing registries."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from importlib import metadata
from typing import Any, NamedTuple

from etl_migration_core.contracts.manifest import ExtensionKind, ExtensionManifest
from etl_migration_core.plugins.policy import (
    PluginTrustError,
    PluginTrustPolicy,
    effective_plugin_mode,
    spi_policy_warnings,
)
from etl_migration_core.plugins.results import (
    EntryPointProvenance,
    PluginErrorMode,
    PluginLoadResult,
)

EntryPointSource = Callable[..., Iterable[Any]]


class Registration(NamedTuple):
    """What a registry's register callback reports for one loaded component.

    ``counted`` is False when the component was already present (for example a provider
    identical to a built-in) and so was accepted without a new registration.
    """

    provides: str
    counted: bool = True


@dataclass(frozen=True, slots=True)
class ExtensionLoadReport:
    """Results of one ``load_extensions`` pass, in entry-point name order."""

    results: tuple[PluginLoadResult, ...]
    loaded: int


def protocol_members(protocol: type) -> tuple[tuple[str, bool], ...]:
    """Return ``(name, is_method)`` for each member a runtime-checkable protocol declares."""
    members: dict[str, bool] = {}
    for klass in reversed(protocol.__mro__):
        if klass is object or not getattr(klass, "_is_protocol", False):
            continue
        for name, value in vars(klass).items():
            if name.startswith("_"):
                continue
            if isinstance(value, property):
                members[name] = False
            elif inspect.isfunction(value) or isinstance(value, (classmethod, staticmethod)):
                members[name] = True
    return tuple(members.items())


def missing_protocol_methods(component: object, protocol: type) -> tuple[str, ...]:
    """Return the protocol methods ``component`` does not implement as callables."""
    return tuple(
        name
        for name, is_method in protocol_members(protocol)
        if is_method and not callable(getattr(component, name, None))
    )


def require_protocol(component: object, protocol: type, label: str) -> None:
    """Fail with a precise message unless ``component`` structurally satisfies ``protocol``.

    ``isinstance`` on a runtime-checkable protocol only checks attribute presence; methods
    are additionally required to be callable.
    """
    for name in missing_protocol_methods(component, protocol):
        raise ValueError(f"{label} must implement {name}()")
    if not isinstance(component, protocol):
        raise ValueError(f"{label} does not implement {protocol.__name__}")


def load_extensions(
    group: str,
    kind: ExtensionKind,
    protocol: type,
    *,
    register: Callable[[Any, str], str | Registration],
    describe: Callable[[Any, EntryPointProvenance], ExtensionManifest],
    allowlist: Collection[str] | None = None,
    mode: str | None = None,
    on_error: PluginErrorMode = "raise",
    entry_points: EntryPointSource | None = None,
) -> ExtensionLoadReport:
    """Discover, vet, and register the installed entry points of one extension group.

    Each entry point passes, in order: the trust policy (allowlist v2 and deployment
    ``mode``), import and instantiation, the ``protocol`` structure check, the SPI
    handshake, ``register(component, origin)``, and ``describe`` (its manifest, built from
    metadata ``register`` has already validated).
    ``on_error="record"`` isolates a broken plugin as a ``failed`` result; ``"raise"``
    propagates the first error. Policy exclusions are ``skipped`` and never imported.
    """
    policy = PluginTrustPolicy(allowlist, effective_plugin_mode(mode))
    discover = metadata.entry_points if entry_points is None else entry_points
    results: list[PluginLoadResult] = []
    loaded = 0
    for entry_point in sorted(discover(group=group), key=lambda item: item.name):
        provenance = EntryPointProvenance.of(entry_point, group)
        decision = policy.decide(entry_point, provenance.name)
        if decision.action == "skip":
            results.append(provenance.skipped(decision.reason or "excluded by plugin policy"))
            continue
        try:
            if decision.action == "reject":
                raise PluginTrustError(decision.reason or "rejected by plugin policy")
            factory = entry_point.load()
            component = factory() if callable(factory) else factory
            label = f"{kind} plugin {type(component).__name__}"
            require_protocol(component, protocol, label)
            warnings = spi_policy_warnings(
                component, label, builtin=decision.builtin, mode=policy.mode
            )
            outcome = register(component, f"plugin:{provenance.name}")
            manifest = describe(component, provenance)
        except Exception as error:
            if on_error == "raise":
                raise
            results.append(provenance.failed(error))
            continue
        registration = outcome if isinstance(outcome, Registration) else Registration(outcome)
        results.append(
            provenance.loaded(registration.provides, manifest=manifest, warnings=warnings)
        )
        loaded += int(registration.counted)
    return ExtensionLoadReport(results=tuple(results), loaded=loaded)


def manifest_for(
    component: object,
    *,
    kind: ExtensionKind,
    extension_id: str,
    provider_version: object,
    capabilities: Iterable[str] = (),
    provenance: EntryPointProvenance | None = None,
) -> ExtensionManifest:
    """Build an extension manifest from component metadata and optional provenance."""
    spi_version = getattr(component, "spi_version", None)
    return ExtensionManifest(
        id=extension_id,
        kind=kind,
        spi_version=spi_version if isinstance(spi_version, str) else None,
        provider_version=str(provider_version),
        distribution=provenance.distribution if provenance else None,
        distribution_version=provenance.distribution_version if provenance else None,
        capabilities=tuple(capabilities),
    )
