"""Default source adapter registry."""

from collections.abc import Collection

from etl_migration_core.plugins import PluginErrorMode, effective_plugin_allowlist
from etl_migration_core.sources.alteryx import AlteryxSourceAdapter
from etl_migration_core.sources.base import SourceAdapter
from etl_migration_core.sources.informatica_idmc import IdmcSourceAdapter
from etl_migration_core.sources.informatica_powercenter import PowerCenterSourceAdapter
from etl_migration_core.sources.registry import BUILTIN_ORIGIN, SourceAdapterRegistry


def create_default_registry(
    *,
    load_entry_points: bool = True,
    plugin_errors: PluginErrorMode = "record",
    plugin_allowlist: Collection[str] | None = None,
    plugin_mode: str | None = None,
) -> SourceAdapterRegistry:
    """Create the built-in adapter registry in deterministic identity order.

    A broken installed plugin is recorded in ``plugin_results`` instead of preventing
    the built-in adapters from loading; pass ``plugin_errors="raise"`` for strict CI checks.
    ``plugin_allowlist=None`` applies the ``ACCELERATOR_PLUGIN_ALLOWLIST`` policy (every
    installed plugin when it is unset, only first-party plugins in server mode); pass a
    collection to override it. ``plugin_mode=None`` reads ``ACCELERATOR_MODE``. A registry
    that loaded entry points is frozen.
    """
    registry = SourceAdapterRegistry(
        (
            AlteryxSourceAdapter(),
            IdmcSourceAdapter(),
            PowerCenterSourceAdapter(),
        )
    )
    if load_entry_points:
        registry.load_entry_points(
            allowlist=effective_plugin_allowlist(plugin_allowlist),
            on_error=plugin_errors,
            mode=plugin_mode,
            freeze=True,
        )
    return registry


def with_builtin_adapters(registry: SourceAdapterRegistry | None) -> SourceAdapterRegistry:
    """Return a registry that holds every built-in adapter plus the adapters in ``registry``.

    Discovery uses this so that built-in formats are recognized identically whether or not
    a caller injected a registry that only contains plugins. Plugin origins and load
    results are preserved. An injected adapter that reuses a built-in ``adapter_id`` but is
    not that built-in adapter raises ``ValueError``, like a duplicate registration.
    """
    builtins = create_default_registry(load_entry_points=False)
    if registry is None:
        return builtins
    missing: list[SourceAdapter] = []
    for builtin in builtins.adapters:
        supplied = registry.get(builtin.adapter_id)
        if supplied is None:
            missing.append(builtin)
        elif type(supplied) is not type(builtin) or (
            registry.origin_of(builtin.adapter_id) != BUILTIN_ORIGIN
        ):
            raise ValueError(
                f"source adapter {type(supplied).__name__} cannot shadow the built-in "
                f"adapter identity: {builtin.adapter_id}"
            )
    if not missing:
        return registry
    return registry.extended(missing)
