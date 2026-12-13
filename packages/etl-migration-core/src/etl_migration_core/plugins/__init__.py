"""Plugin loading, trust policy, fault model, and load bookkeeping shared by all registries.

Every name that lived in the former ``etl_migration_core.plugins`` module is re-exported
here unchanged.
"""

from etl_migration_core.plugins.faults import (
    DOCUMENTED_OUTCOMES,
    ExtensionFault,
    ExtensionFaultError,
    RegistryFrozenError,
    guard_extension,
)
from etl_migration_core.plugins.loader import (
    ExtensionLoadReport,
    Registration,
    load_extensions,
    manifest_for,
    missing_protocol_methods,
    protocol_members,
    require_protocol,
)
from etl_migration_core.plugins.policy import (
    BUILTIN_DISTRIBUTIONS,
    PLUGIN_ALLOWLIST_ENV,
    PLUGIN_MODE_ENV,
    AllowlistEntry,
    PluginMode,
    PluginTrustError,
    PluginTrustPolicy,
    TrustDecision,
    canonical_distribution_name,
    distribution_fingerprints,
    effective_plugin_allowlist,
    effective_plugin_mode,
    is_builtin_distribution,
    parse_allowlist,
    parse_allowlist_entry,
    plugin_allowlist_from_environment,
    require_compatible_spi,
    spi_policy_warnings,
)
from etl_migration_core.plugins.results import (
    EntryPointProvenance,
    PluginErrorMode,
    PluginLoadResult,
    fault_detail,
    logger,
)

__all__ = [
    "BUILTIN_DISTRIBUTIONS",
    "DOCUMENTED_OUTCOMES",
    "PLUGIN_ALLOWLIST_ENV",
    "PLUGIN_MODE_ENV",
    "AllowlistEntry",
    "EntryPointProvenance",
    "ExtensionFault",
    "ExtensionFaultError",
    "ExtensionLoadReport",
    "PluginErrorMode",
    "PluginLoadResult",
    "PluginMode",
    "PluginTrustError",
    "PluginTrustPolicy",
    "Registration",
    "RegistryFrozenError",
    "TrustDecision",
    "canonical_distribution_name",
    "distribution_fingerprints",
    "effective_plugin_allowlist",
    "effective_plugin_mode",
    "fault_detail",
    "guard_extension",
    "is_builtin_distribution",
    "load_extensions",
    "logger",
    "manifest_for",
    "missing_protocol_methods",
    "parse_allowlist",
    "parse_allowlist_entry",
    "plugin_allowlist_from_environment",
    "protocol_members",
    "require_compatible_spi",
    "require_protocol",
    "spi_policy_warnings",
]
