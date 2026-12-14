---
title: System Architecture
description: End-to-end accelerator architecture, pluggable packages, compiler boundaries, and Fabric ALM topology
ms.date: 2026-12-08
---

## Overview

This architecture covers the end-to-end component boundaries, canonical
intermediate representation, pluggable target-platform SPI, and deployment
topology of the **Microsoft Fabric ETL Migration Accelerator**.

![Pluggable Solution Architecture](arch-02-pluggable-solution-architecture.vsdx.fig.png)

## Pluggable Package and Extension Architecture

The codebase is organized as a multi-package Python monorepo separating canonical ETL IR, target-neutral portfolio assessment, target-platform providers, and the runtime application shell. The work moves through separate stages (see [Stage separation](#stage-separation)). In the local Python Jinja2 + HTMX workbench (`src/accelerator/ui`), portfolio assessment (**Portfolio**, **Workflows**, **Migration Plan**, **Capacity Sizing**, and **Technical Details**) is separated from target-platform selection, Fabric code generation, and GitOps dispatch (**Fabric Deployment**). See [Building Source and Target Plugins](../Guides/building-plugins.md) and the [Pluggable Architecture Implementation Plan](../Planning/pluggable-architecture-implementation-plan.md).

| Package | PyPI distribution | Responsibilities |
| :--- | :--- | :--- |
| Core IR and SPI | `etl-migration-core` | Canonical `EtlPackage` IR (including Alteryx `parsed_config`), secure staging & archive safety (`io/archive.py`, `io/limits.py`, `intake/schemas.py`), built-in Azure Retail list pricing (`pricing/`), pluggable source discovery protocols (`SourceFileDiscoveryAdapter`, `SourceArchiveDiscoveryAdapter`, `SourceDirectoryDiscoveryAdapter`), built-in source adapters, `PricingProviderRegistry` (`etl_migration.pricing`), and complete `TargetPlatformRegistry` SPI (`evaluate`, `capacity`, `codegen`, `validate`, `dry_run`, `deploy`) with fail-closed placeholders for `databricks`, `synapse`, and `snowflake` |
| Portfolio Assessment | `etl-portfolio-assessment` | Target-neutral complexity, base effort, workload profile, per-file fault-isolated redacted evidence, and stateless `etl-assess` CLI |
| Organization Pricing Plugin | `etl-pricing-org` | Optional commercial discount provider (`etl_migration.pricing` entry point, `org-pricing` extra) supplying organization Fabric CU-month and Databricks DBU/VM discount profiles over built-in Azure Retail list pricing when enabled |
| Databricks Source Plugin | `etl-source-databricks` | Databricks Excel inventory parsing, invalid-row auto-exclusion (`ExcludedCapacityRow`), `RunSettings` overrides, 1,239+ official Azure VM SKU catalog (`vm_catalog.py`), public Azure Retail VM rate derivation (`azure_retail_pricing.py`), and observed-period Fabric Spark capacity sizing (`model v1.3.0`) |
| Microsoft Fabric Provider | `etl-target-fabric` | Static Fabric assessment (`assessment/`), compiler-grounded fit evaluation (`evaluation/`), F-SKU capacity model (`Smoothed Minimum`, `Balanced`, `Peak`, including Alteryx IR profiling), Dataflow Gen2 / PySpark / Pipeline compilers + deterministic `expr_ast.py` & `m_literals.py`, modular artifact writer & notebook encoder, dry-run planner (`FabricTargetDryRunPlanner`), and stateless `etl-fabric` CLI |
| Application Shell | `fabric-etl-migration-accelerator` | FastAPI local/server API (`/livez`, `/readyz`, `/api/targets`, `/api/admin/pricing`, paginated `GET /api/runs`, generation jobs, `X-Request-ID`), server-rendered Jinja2 + HTMX Python UI (`src/accelerator/ui/` with pure-Python SVG DAG rendering, `/ui/admin/features` toggle & pricing editor), SQLite WAL `RunStoreProtocol` (schema v12 including `feature_flags` and `pricing_config`) + decomposed runtime collaborators (`SnapshotManager`, `CapacityService`, `PublicationService`, `TargetOrchestrator`), event-driven worker pool, unified `CiDeploymentDispatcher`, structured JSON logging, Typer CLI (`tool`), and Desktop shell |

## System Context

```mermaid
flowchart LR
    Estate[Alteryx, PowerCenter & IDMC Exports] --> UI[Python Jinja2+HTMX UI & Typer CLI]
    UI --> API[Loopback FastAPI & Assessment Service]
    API --> State[(SQLite WAL & Immutable Snapshots)]
    API --> Artifacts[Deterministic Fabric Envelopes]
    API --> Dispatch[GitHub Actions / GitLab CI Dispatch]
    Dispatch --> OIDC[Microsoft Entra OIDC Federation]
    OIDC --> Fabric[Microsoft Fabric Development Workspace]
    Fabric --> GitSync[Fabric Git commitToGit]
    GitSync --> Git[Connected GitHub Branch]
    Fabric --> Alm[Fabric Deployment Pipeline]
    Alm --> Test[Fabric Test Workspace]
    Test --> Prod[Fabric Production Workspace]
    Alm --> Variables[Stage Variable Library State]
```

## Multi-Source Canonical Compiler Pipeline

```mermaid
flowchart TB
    Intake[Secure Archive & Path Staging] --> Detect[Source Adapter Registry]
    Detect --> AYX[Alteryx Designer Adapter]
    Detect --> PC[Informatica PowerCenter XML Adapter]
    Detect --> IDMC[Informatica IDMC Package Adapter]
    AYX --> IR[Canonical ETL Graph & Metadata IR]
    PC --> IR
    IDMC --> IR
    IR --> Assess[Stage 1: Static Portfolio Assessment, no compiler runs]
    Assess --> Static[(Static result: routing_basis static_mapping)]
    Static --> Fit[Stage 2: Fabric Fit, compilers confirm each route]
    IR --> Fit
    Fit --> Confirmed[(Stored fit: routing_basis compiler_confirmed)]
    IR --> Gen[Stage 3: Generation]
    Confirmed --> Gen
    Gen --> DF[Dataflow Gen2 M Compiler]
    Gen --> NB[Fabric PySpark Notebook Compiler]
    Gen --> PL[Fabric Data Pipeline Bundler]
    DF --> Candidates[Compiled Candidates]
    NB --> Candidates
    PL --> Candidates
    Candidates --> Env[Create-Item Envelopes When the Writer Runs]
    Candidates --> Cache[Candidate Cache and ArtifactSet Projection]
    Cache --> Jobs[Durable Generation Jobs]
```

The cache is not a second writer. Synchronous generate still owns file output.
Preview returns candidates without updating the shared artifact directory.
Generation jobs read and fill the same cache and do not call the artifact
writer.

## Stage separation

Portfolio assessment, Fabric fit, generation, and deployment are separate
stages with separate storage and cache keys. The local portal, API, and CLI
all follow them.

| Stage | Entry points | Runs a compiler | Stores | Cache or version key |
| :--- | :--- | :--- | :--- | :--- |
| 1. Portfolio assessment | `POST /api/runs`, `tool assess`, `etl-assess` | No | Static result on the run, plus the target-neutral baseline | `assessment_cache_key` and `neutral_cache_key`, with no compiler version |
| 2. Fabric fit | `POST /api/runs/{id}/targets/fabric/evaluate`, opening **Fabric Deployment**, any route that builds artifacts | Yes | One evaluation per asset in `target_evaluations` | `fabric_fit_key`, saved on every evaluation |
| 3. Generation | `generate`, `previews`, `candidates`, `bundle`, publications, generation jobs | Yes | Candidate cache and, for writers, an artifact tree | `candidate_cache_key` |
| 4. Deployment | Dry run and CI dispatch | No | Nothing locally | Not applicable |

Stage 1 is static. Its Fabric target, wave, and effort come from the support
matrix, and `routing_basis` is `static_mapping`. Stage 2 asks the compilers
which Fabric items each workflow can actually produce. `GET /api/runs/{id}`
then returns the stored static result with those three fields replaced by the
stored evaluation, and `routing_basis` becomes `compiler_confirmed`. The
replacement is applied only while the evaluation's `fabric_fit_key` matches the
installed compiler, rules, and support-table versions. After a version change
the run reads as `static_mapping` again until stage 2 runs again. The stored
static result is never edited.

A run stored before this split has no recorded basis. It is served as stored
and reports `compiler_confirmed`, because its results already came from the
compilers. Confirming it again changes nothing in its assessment.

Routes that write an artifact tree take their bundle composition from the
confirmed target components, so they confirm the fit first. That covers
`generate`, `previews`, package downloads, and publications. Routes that only
compile candidates do not read the assessment and do not confirm it: generation
jobs and `GET /api/runs/{id}/workflows/{index}/candidates`.

Everything that follows routing follows the basis. Capacity, remaining effort,
and the portfolio counts change when a run is confirmed. The portal shows the
basis on those pages and refetches capacity when it changes. Assessment exports
carry it in the `X-Routing-Basis` response header because their file formats are
fixed contracts.

The boundaries are enforced by `tests/test_stage_separation.py`:

* `etl_target_fabric.assessment` imports no compiler, evaluation, application,
  provider, or delivery module, and a run of portfolio assessment with every
  compiler entry point disabled completes.
* `etl-portfolio-assessment` imports no `etl_target_*` module, and
  `etl-migration-core` imports neither.
* Compilers do not import the evaluation or application layers.
* The old import paths `etl_target_fabric.assessment.evaluator` and
  `etl_target_fabric.assessment.portfolio.FabricAssessmentApplication` still
  resolve, lazily, to the relocated code.

Gaps that remain:

* Stage 1 is still Fabric-flavored. Its routing comes from the Fabric support
  matrix. The target-free view is the neutral baseline
  (`GET /api/runs/{id}/neutral-assessment`).
* Stages 2 and 3 each run the compilers. The candidate cache serves generation
  only, so a first generation after confirmation compiles again.
* Alteryx generation and fit still read the legacy workflow graph, not canonical
  IR. Informatica sources and the target SPI generator already consume
  canonical IR.
* The local run service still calls Fabric classes directly. Other targets can
  be evaluated generically through the registry, but only Fabric confirms the
  stored assessment.

## Local generation runtime

Completed assessments can be compiled in two ways.

Synchronous `POST /api/runs/{id}/generate` and `POST /api/runs/{id}/previews`
remain the analyst paths. Generate writes the Fabric artifact tree and returns
the candidate list. Preview does not update the shared artifact directory.
`tool generate` is the CLI path for a persisted tree. There is no CLI command
for generation jobs.

`POST /api/runs/{id}/jobs?target=notebook|dataflow|pipeline` returns `202` and
a queued job. `GET /api/runs/{id}/jobs` lists jobs for that run. A completed
job carries candidates and does not write `generated-fabric-workflows`.
`GET /api/runs/{id}/workflows/{index}/candidates` returns one workflow from the
same compiler path. The index is zero-based in the confirmed snapshot. Jobs
accept one target. They do not accept `both` or `all`.

The worker claims a job with a lease epoch, the same fencing pattern used for
assessment runs. A job interrupted five times is failed and must be submitted
again. Disk errors, database errors, and `ValueError` contract failures,
including an unsupported source, fail the job or the synchronous write. One
workflow's unexpected fault becomes a blocked candidate prefixed with
`unexpected generation fault`, and that fault is not cached. Compiler-returned
scaffold and blocked results are cached.

Candidate keys start with `candidate:` and fold the source hash, display path,
platform, target, asset id, and the compiler, IR, graph, and rules versions.
The matching [ArtifactSet](../../packages/etl-migration-core/src/etl_migration_core/contracts/artifacts.py)
JSON is stored under `artifact:` plus that key. `ArtifactSet` carries identity,
validation state, and diagnostics for one workflow and one target kind. Its
`files` collection is empty. [project_candidate](../../src/accelerator/runtime/artifacts.py)
must not create an artifact tree. `write_candidates` remains the Fabric disk
writer.

Schema 7 appends `generation_jobs`, and schema 8 appends `runs.assessment_basis`.
Candidate JSON stays in the existing cache table. The schema-4 baseline is
unchanged, so a database written by the last release still migrates forward.

Plugin registration calls `require_compatible_spi` (host SPI `1.1.0`). A
declared `spi_version` must have the host's major version and a minor version
no newer than the host's; anything else, including `2.0.0`, fails registration
and is reported as a plugin load failure. A missing `spi_version` means
`1.0.0`: built-ins and placeholders keep loading, and an entry-point plugin
without it loads with a warning in local and desktop mode but is rejected in
server mode unless it is first-party. See
[ADR-002](ADR-002-plugin-contract-v2.md) for the trust policy.

## Scale-out topology

One image runs in three shapes. The single-host shape (`ACCELERATOR_ROLE=all`, SQLite,
`ACCELERATOR_OBJECT_BACKEND=local`) is the default for local, desktop, and single-server
installs, and its code paths are unchanged. The scaled-out shape separates roles:

```text
           HTTPS ingress (HTTP-concurrency autoscale)
                         |
             +-----------+-----------+
             |  api replica  x N     |  ACCELERATOR_ROLE=api: HTTP only
             +-----------+-----------+
     state, queue  |           | snapshots, publications (managed identity)
                   v           v
        PostgreSQL 16     Azure Blob Storage (private container)
                   ^           ^
     claims, leases|           | materialize + SHA-256 verify into a bounded cache
             +-----+-----------+-----+
             |  worker replica x M   |  ACCELERATOR_ROLE=worker: queue only
             +-----------------------+  (KEDA PostgreSQL rule on queued + running work)
```

`accelerator.runtime.objects` defines the `ObjectStore` protocol (`put_file`,
`put_bytes`, `get_to_path`, `open_stream`, `read_bytes`, `exists`, `sha256`,
`delete_prefix`, `list_prefix`, `check`) with two implementations: `LocalObjectStore`
(keys map onto the state-directory layout) and `AzureBlobObjectStore`. With a shared store,
`SnapshotManager` records object keys instead of local paths and `local_path(item)`
materializes a confirmed file into the replica's `ObjectCache` on first use, verifying its
SHA-256; `PublicationService` uploads artifacts before their manifest and materializes a
publication before the unchanged local checks and deterministic archive run on it.
Retention sweeps unreferenced object groups after the relational pass. See
[Scale-Out Deployment](../Guides/scale-out-deployment.md) for the key layout and the Azure
Container Apps template.

## Application module map

The `accelerator` application package (`src/accelerator`) is split by layer. Lower
layers never import higher ones.

| Layer | Modules | Responsibility |
| --- | --- | --- |
| Runtime | `runtime/runs.py` (`RunService` facade), `repository`, `store`, `run_context`, `run_reader`, `run_queue`, `assessment_service`, `generation_service`, `artifact_service`, `capacity`, `pricing_config`, `feature_flag_service`, `exports`, `snapshots`, `targets`, `publications`, `audit`, `metrics`, `limits`, `principal`, `objects/` (`base`, `local`, `azure_blob`, `cache`, `snapshot_objects`, `publication_objects`, `gc`) | Run store, work claims, assessment, generation, artifacts, capacity, caller scope, and the local or Azure Blob object store for snapshots and publications. `RunService` only delegates; each service shares one `RunContext`. |
| Intake | `intake/uploads.py`, `intake/sharepoint.py` | Bounded browser-upload staging and SharePoint folder staging, shared by the API and the UI. |
| UI | `ui/router.py` (`create_ui_router`, `STATIC_DIR`), `ui/routes/` (`portfolio`, `admin`, `intake`, `runs`, `plan`, `technical`, `capacity`, `deployment`), `ui/viewmodels.py`, `ui/dependencies.py`, `ui/templating.py`, `ui/readiness.py`, `ui/graph_svg.py`, `ui/offline_dashboard.py` | Server-rendered Jinja2 + HTMX workbench. Pages receive server services through `UIDependencies` (callables injected by the server), which also holds the shared feature guard and the 404 run lookup. |
| Server | `server/app.py` (application, middleware, lifespan), `server/api.py` (historical `accelerator.server.api:app` path), `server/routes/` (`health`, `intake`, `plugins`, `admin`, `targets`, `runs`, `capacity`, `deploy`), `server/worker.py`, `server/dependencies.py`, `server/auth.py`, `server/deployment.py`, `server/schemas.py` | HTTP API, authentication and route policies, background worker, and the UI mount. |
| Entry points | `api.py` (`accelerator.api:app`), `cli/app.py`, `desktop/`, `desktop_entry.py` | Process entry points over the server and runtime. |

The layering is enforced twice: `tests/test_layering.py` scans every import with `ast`,
and `lint-imports` checks the `[tool.importlinter]` contracts in `pyproject.toml` in CI.

* Workspace packages (`packages/*`) never import `accelerator`.
* `accelerator.runtime` never imports `accelerator.server` or `accelerator.ui`.
* `accelerator.ui` never imports `accelerator.server`.
* `accelerator.server` imports the UI only through `accelerator.ui.router` (the mount in
  `server/app.py`) and `accelerator.ui.offline_dashboard` (the dashboard export route).
* `etl_migration_core` never imports `etl_target_fabric`, `etl_source_databricks`, or
  `etl_portfolio_assessment`, except the deprecated lazy `AlteryxPathTargetEvaluator`
  re-export in `contracts/spi.py`.

`tests/test_layering.py` also keeps every module in `src/accelerator` at 800 lines or
fewer; a larger module needs an entry with a reason in its `SIZE_ALLOWLIST`.

## Key Architectural Invariants

1. **Source-Neutral Canonical IR (`ADR-001`)**: Alteryx `.yxmd/.yxmc/.yxwz/.yxzp`, Informatica PowerCenter `powrmart.dtd` XML, and Informatica IDMC export ZIPs normalize into a single versioned `EtlPackage` / `EtlAsset` / `EtlGraph` representation before target routing.
2. **Native-First Target Routing**: the Fabric fit stage decides these routes with the compilers. Portfolio assessment only maps statically.
   - **Dataflow Gen2** is selected first when all stages map cleanly to Power Query M (`allowFastCopy: false` and `loadEnabled: false` by default until destinations are bound; Alteryx `ToolContainer` hierarchy maps to `queryGroups`).
   - **Fabric Notebook (PySpark)** is selected when DAG operations require PySpark windowing, complex joins/aggregations, or explicit `transform_bindings` extension hooks.
   - PowerCenter conditions bind `AND` more tightly than `OR` unless parentheses override it.
     Quoted text is not split on Boolean keywords.
   - **Data Pipeline** orchestrates multi-item bundles (`RefreshDataflow` → `TridentNotebook`) or IDMC taskflows when cross-item sequencing is required.
3. **Fail-Closed Scaffolds**: Unsupported transformations, macros, or multi-mapping bundles never emit runnable-looking `*-create-item.json` envelopes; they emit explicit `*-diagnostics.json` design evidence.
4. **Dispatch-Only Secretless CI/CD**: The local backend triggers pre-existing `.github/workflows/deploy-fabric-artifacts.yml` or `.gitlab-ci.yml` workflows on allowlisted repositories and authenticates to Fabric `dev` workspaces via **Microsoft Entra Workload Identity Federation (OIDC)** with definition readback and `executeQuery` validation.
5. **Fabric-Authoritative ALM**: GitHub deployments bootstrap Development, Fabric commits validated workspace definitions to the connected branch, and manually approved Deployment Pipeline operations promote adjacent Test and Production stages.
6. **Stage-Specific Configuration**: Variable Library definitions deploy with supported items, while each workspace independently selects and verifies its active value set.
7. Generation jobs cache candidates and do not write files. Synchronous generate and preview remain the file-writing and preview paths. See [ADR-L18](../Planning/local-architecture-decisions.md#adr-l18-cached-generation-jobs-and-neutral-artifact-projection).
8. Plugin registration treats a missing `spi_version` as `1.0.0` and rejects an incompatible declaration (a different major or a newer minor than the host SPI) before the plugin is marked loaded. In server mode, non-first-party plugins load only when allowlisted (optionally pinned by version and SHA-256) and must declare `spi_version`.
9. Portfolio assessment never runs a compiler. Fabric routing is confirmed in a separate stage, and every result says which basis produced it. See [Stage separation](#stage-separation) and [ADR-L19](../Planning/local-architecture-decisions.md#adr-l19-static-portfolio-assessment-and-a-separate-fabric-fit-stage).

## Quality Attributes (Well-Architected Alignment)

| Pillar | Architectural Control | Verification |
| --- | --- | --- |
| **Security** | `defusedxml` across all XML parse paths, archive-bomb budgets, streaming `IdmcExportClient` guards, `server` mode Bearer auth + `ACCELERATOR_ALLOWED_HOSTS` + local-FS lockout, non-root container, `FabricApi.psm1` LRO origin check, Entra OIDC, CodeQL + `pip-audit`/`npm audit` | [`docs/Security/threat-model.md`](../Security/threat-model.md), `tests/test_api.py`, `tests/test_idmc_export_client.py`, `tests/test_acceptance.py` |
| **Reliability** | SQLite WAL (`RunStoreProtocol`), lease-epoch fencing for assessment runs and generation jobs, event-driven worker wakeup, per-workflow assessment/evidence/generation fault isolation, idempotent Development deployment, conflict-aware Git synchronization | `tests/test_generation_hardening.py`, `tests/test_stage_separation.py`, `tests/test_delivery.py`, `tests/test_acceptance.py` |
| **Operational Excellence** | Deterministic caching keyed by compiler and rules versions, a sample-estate golden digest, OpenAPI contract checks, `/livez` + `/readyz` probes, `X-Request-ID` & structured JSON logging, manual environment approvals, adjacent-stage promotion, and stage-specific value sets | [`docs/Guides/developer-contribution-guide.md`](../Guides/developer-contribution-guide.md), [`docs/Guides/fabric-ci-cd-setup.md`](../Guides/fabric-ci-cd-setup.md), `tests/test_openapi_contract.py` |
| **Performance Efficiency** | Configurable worker concurrency (`ACCELERATOR_WORKER_CONCURRENCY`), parallel target SPI execution, per-item snapshot verification on single-workflow reads, optional `write_plan=false` single-target writes, SHA-256 deduplication, streaming archive inspection up to `2 GiB` | `tests/test_discovery.py`, `tests/test_assessment.py`, `tests/test_runtime_resilience.py`, `tests/test_phase2_architecture.py` |
