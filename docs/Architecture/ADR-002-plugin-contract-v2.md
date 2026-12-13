# ADR-002: Plugin Contract v2

## Status

Accepted for implementation in `etl-migration-core` 1.x (host SPI `1.1.0`).
The out-of-process plugin host is deferred (see [Deferred: out-of-process plugin
host](#deferred-out-of-process-plugin-host)).

## Context

ADR-001 introduced source adapters, target providers, and the canonical IR.
Pricing providers followed. By late 2026 the plugin surface had grown three
near-identical entry-point loops (sources, targets, pricing), three separate fault
models, and an SPI handshake that compared versions for exact equality, so any
additive change to the SPI would have rejected every existing plugin.

Trust was coarse: `ACCELERATOR_PLUGIN_ALLOWLIST` held entry-point names only, and a
server deployment loaded every installed distribution when it was unset. The
"neutral" core also still carried Fabric-specific contracts: the
`AlteryxPathTargetEvaluator` protocol, Fabric-only field names on
`PricingDiscountProfile`, `SourceFabricDesign`, and an import cycle between
`sources` and `intake` that was papered over with a lazy import.

## Decision

### 1. Versioned, semver-compatible SPI

- `IR_SPI_VERSION` is `1.1.0`. The 1.1 additions (manifests, meters, conformance
  kit, frozen registries) are additive.
- `etl_migration_core.contracts.compat` defines compatibility: a plugin declaring
  `M.m[.p]` runs on host `M.n` when the majors match and `m <= n`. Patch and
  pre-release suffixes never matter. Every registry uses this rule through
  `require_compatible_spi`.
- A plugin that does not declare `spi_version` is assumed to target the `1.0.0`
  baseline. Loading it through an entry point adds a `PLUGIN_COMPATIBILITY_WARNING`
  diagnostic in `local` and `desktop` mode. In `server` mode such a plugin is
  rejected unless it ships in a first-party distribution.
- `contracts.manifest.ExtensionManifest` (`id`, `kind`, `spi_version`,
  `provider_version`, `distribution`, `distribution_version`, `capabilities`) is the
  host's record of every extension. Each `PluginLoadResult` carries its manifest and
  any warnings, and each registry exposes `manifests`.

### 2. One loader, one fault model, frozen registries

- `etl_migration_core.plugins` is a package (`results`, `policy`, `faults`, `loader`)
  that re-exports every name of the former module.
- `plugins.loader.load_extensions(group, kind, protocol, *, register, describe,
  allowlist, mode, on_error)` is the only entry-point loop. For each entry point it
  applies the trust policy, imports and instantiates the factory, checks the
  `@runtime_checkable` protocol (including that protocol methods are callable),
  applies the SPI handshake, registers, and records a manifest. Registry-specific
  rules (for example, a target plugin replacing a placeholder) live in the
  `register` callback.
- `plugins.faults.ExtensionFaultError` is the base of `SourceAdapterFaultError`,
  `TargetProviderFaultError`, and `PricingProviderFaultError`, which keep their
  constructors, attributes, and messages. One `guard_extension` context manager
  converts unexpected exceptions; each registry chooses which exceptions are
  documented outcomes (pricing treats every exception as a fault).
- Registries have `freeze()`. The default factories (`create_default_registry`,
  `create_target_registry`, `create_default_pricing_registry`) freeze a registry after
  loading entry points; `register()` or `load_entry_points()` on a frozen registry
  raises `RegistryFrozenError`. `SourceAdapterRegistry.extended()` returns a frozen
  copy of a frozen registry.

### 3. Trust policy

Plugins are **fully trusted, in-process Python code**. Importing a plugin executes
it with every privilege of the accelerator process: file system, network, secrets in
the environment, and the run database. The policy below decides whether a
distribution is imported at all; nothing sandboxes it afterwards.

- Allowlist v2 tokens: `name[==version][@sha256:<64 hex>]`. `name` matches an
  entry-point name or a distribution name (PEP 503 normalized), so bare entry-point
  names keep working. `==version` pins the installed distribution version.
  `@sha256:` pins its content: the SHA-256 of the installed `RECORD` file (after the
  host re-verifies every file hash listed in `RECORD`), or the SHA-256 of the wheel
  it was installed from when the installer recorded one (PEP 610
  `direct_url.json`). Every matching token must hold; a violated pin is a
  `failed` load, a non-matching entry point is `skipped`. A malformed token fails
  configuration.
- Mode comes from an injectable `mode` / `plugin_mode` parameter, defaulting to
  `ACCELERATOR_MODE` (`local` when unset, `server` for unrecognized values). The core
  reads the variable itself and never imports the application shell.
- Without an allowlist, `local` and `desktop` load every installed plugin; `server`
  is deny-by-default and loads only first-party distributions
  (`BUILTIN_DISTRIBUTIONS`: `etl-migration-core`, `etl-portfolio-assessment`,
  `etl-pricing-org`, `etl-source-databricks`, `etl-target-fabric`,
  `fabric-etl-migration-accelerator`). With an allowlist, it governs every entry
  point, first-party included, exactly as before.

### 4. A neutral core

- `AlteryxPathTargetEvaluator` moved to `etl_target_fabric.protocols`. The core
  registry's `evaluate_alteryx_path` checks the method structurally, so the core no
  longer depends on the protocol.
- `PricingDiscountProfile.meters: dict[str, MeterRate]` is the generic rate table
  (`MeterRate(unit, unit_price, discount)`). The named Fabric, Databricks, and VM
  fields remain and stay in sync with their meters (`LEGACY_PRICING_FIELDS`): either
  form builds the same profile, an explicit named field wins over a conflicting
  meter, `model_copy(update=...)` re-validates so both views stay consistent, and
  other meter keys (for example `snowflake.credit`) are preserved. All price
  computations still read the named fields, so characterization vectors are
  unchanged.
- `SourceTargetDesign` is the neutral alias of `SourceFabricDesign`; the class name
  is kept so persisted payloads and API schema names do not change.
- `etl_migration_core.io` (`archive`, `limits`) sits below both `intake` and
  `sources`. Source adapters import archive validation and `DiscoveryLimits` from
  there, which removes the `sources -> intake -> sources` cycle and the lazy import in
  `DiscoveryService`.
- `etl_target_fabric.provider` uses the single `FABRIC_PROVIDER_VERSION` constant
  from `delivery.deployer`, dispatches capacity profiles through a `SourcePlatform`
  map, and declares `spi_version`.

### 5. Conformance kit

`etl_migration_core.contracts.testing` exposes `assert_source_adapter_conforms`,
`assert_target_provider_conforms`, and `assert_pricing_provider_conforms`. They run
the plugin through the host registries and check SPI compatibility, manifest identity,
protocol structure, deterministic and JSON-stable IR, capability gates, documented
failure modes, and pricing meter consistency. The repository runs them against every
built-in, `etl-pricing-org`, `etl-source-databricks`, and both example plugins
(`tests/test_plugin_contract_v2.py`).

## Compatibility

| Surface | v1 behavior | v2 behavior |
| :--- | :--- | :--- |
| `spi_version` | Exact match with host; missing meant host version | Semver: same major, minor not newer; missing means `1.0.0` |
| `from etl_migration_core.plugins import ...` | Module | Package re-exporting the same names |
| `contracts.spi.AlteryxPathTargetEvaluator` | Defined in core | Deprecated re-export (`DeprecationWarning`) of the Fabric protocol |
| `PricingDiscountProfile` named fields | Only representation | Still first-class; `meters` added and kept in sync |
| `intake.archive`, `intake.domain.DiscoveryLimits`/`SkipReason` | Implementations | Re-exports of `etl_migration_core.io` |
| `assert_source_adapter_conformance`, `assert_target_provider_conformance` | Conformance helpers | Kept; delegate to the new helpers with the original scope |
| Allowlist bare names | Entry-point names | Entry-point or distribution names |
| `ACCELERATOR_MODE=server`, no allowlist | Loads every plugin | Loads first-party plugins only |
| Registries from default factories | Mutable | Frozen after loading entry points |
| `PluginLoadResult` | No manifest | Adds `manifest` and `warnings` (additive API fields) |

## Migration notes for plugin authors

1. Declare `spi_version` on your adapter or provider class, set to the lowest SPI you
   need (`"1.0.0"` if you use nothing from 1.1). Server deployments reject non-built-in
   plugins that omit it.
2. Import `AlteryxPathTargetEvaluator` from `etl_target_fabric.protocols` if you use it.
3. New pricing plugins may populate `meters` instead of, or in addition to, the named
   fields. Use the meter constants in `etl_migration_core.contracts.spi`.
4. Import archive helpers from `etl_migration_core.io` rather than
   `etl_migration_core.intake`.
5. Call the conformance helpers from your test suite, with
   `require_spi_version=True`.
6. Give operators the values to pin: your distribution name and version, and the
   output of `etl_migration_core.plugins.distribution_fingerprints` after installation.
7. Do not register into a registry returned by a default factory; build your own
   `SourceAdapterRegistry`, `TargetPlatformRegistry`, or `PricingProviderRegistry`
   instead.

## Deferred: out-of-process plugin host

**Status: deferred.** A spike considered running each third-party plugin in a
separate worker process that speaks a JSON-RPC protocol over stdio, with the host
holding only a proxy object that implements the same protocols.

Benefits:

- Real isolation: a plugin cannot read host memory or secrets, and an operating system
  sandbox (job objects, seccomp, containers) can restrict its file system and network.
- Crashes, hangs, and memory blow-ups are contained by process limits and timeouts
  instead of the run lease.
- Plugins could pin their own dependencies and even their own Python version.

Costs and risks:

- Every SPI call crosses a serialization boundary. The IR is already Pydantic, but
  `Path` arguments become staged-file handles, and large packages pay a copy on every
  call; codegen and capacity paths call providers per asset.
- Optional `@runtime_checkable` capability protocols must be re-expressed as
  manifest-declared capabilities, and object identity checks (such as a provider
  identical to a built-in) no longer apply.
- Worker lifecycle, pooling, version negotiation, and Windows desktop packaging add
  significant operational surface.
- It does not remove the need for a trust decision: an isolated but malicious plugin
  still returns attacker-controlled assessments.

The v2 manifest, the single loader, and the protocol-structure checks are the seams an
out-of-process host would plug into. Revisit when a deployment must run plugins it does
not trust, or when a plugin needs dependencies that conflict with the host.

## Consequences

- Additive SPI releases no longer break installed plugins.
- Server deployments are secure by default and can pin plugins by version and content.
- Plugin bugs are reported with one fault vocabulary across sources, targets, and
  pricing.
- The neutral core no longer names Fabric-only constructs in its contracts, while all
  existing imports keep working.
- `compile_asset_targets` was not adopted for single-kind generation in
  `FabricTargetCodeGenerator` and `etl-fabric compile`: outputs are identical, but it
  compiles every kind, so per-kind generation would do two to three times the work.
  It remains the right call where several kinds are needed for one asset
  (`evaluation.native_route`).
