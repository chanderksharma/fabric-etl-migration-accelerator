---
title: Microsoft Fabric ETL Migration Accelerator
description: Assess legacy ETL estates and generate governed Microsoft Fabric migration artifacts
---

---

## Description

Enterprise customers migrating legacy ETL estates (hundreds to thousands of Alteryx workflows, Informatica PowerCenter repository XML exports, Informatica IDMC packages, and Databricks job inventories) to Microsoft Fabric face manual, error-prone inventorying, inconsistent effort estimation, and unsafe ad-hoc code rewrites.

The **Microsoft Fabric ETL Migration Accelerator** solves these delivery challenges with a deterministic, non-AI compiler and portfolio workbench:

| Capability | Business & Engineering Outcome |
| --- | --- |
| **Multi-Source Discovery & Safety** | Recursively inventories built-in Alteryx and Informatica formats plus installed source plugins. The separately packaged Databricks plugin accepts approved job-inventory workbooks (`.xlsx`) without coupling Databricks rules to the core adapters. Archive-bomb, path-traversal, XML, and SHA-256 controls apply; imported source content is never executed. |
| **Canonical ETL Graph & Effort Model** | Normalizes heterogeneous ETL graphs into a versioned canonical intermediate representation (IR), scoring complexity, wave placement, source/destination registers, and practical residual engineering effort capped at 21 days per workflow. |
| **Compiler-Grounded Fabric Generation** | Compiles supported DAGs natively into **Dataflow Gen2** (`mashup.pq` + `queryMetadata.json`), **Fabric PySpark Notebooks** (`.ipynb`), and **Fabric Data Pipelines** (`pipeline-content.json`), while isolating unsupported operations as explicit, non-deployable `scaffold` diagnostics. |
| **Secretless CI/CD & Governed ALM** | GitHub Actions and GitLab CI authenticate through Microsoft Entra Workload Identity Federation to deploy Development artifacts, provision Fabric Deployment Pipelines, and promote reviewed Selected/All scopes through protected Test and Production environments. |

![Pluggable & Extensible ETL Migration Solution Architecture](docs/Architecture/arch-02-pluggable-solution-architecture.vsdx.fig.png)

---

## Getting Started

Take these quick actions depending on your role:

1. **Explore the Architecture & Capabilities**: Read [System Architecture](docs/Architecture/system-architecture.md), [ADR-001: Source Adapters & Canonical ETL IR](docs/Architecture/ADR-001-etl-source-adapters.md), [Building Source and Target Plugins](docs/Guides/building-plugins.md), and [Release Notes v1.0.0](docs/Release/release-notes.md).
2. **Walk Through Every Feature**: Follow the [User Guide](docs/Guides/user-guide.md) and [Getting Started Guide](docs/Guides/getting-started.md) using the repository's built-in synthetic Alteryx (`alteryx-workflows/`) and Informatica (`tests/fixtures/`) estates.
3. **Configure Fabric Dev CI/CD**: Follow [Fabric CI/CD Setup](docs/Guides/fabric-ci-cd-setup.md) to connect GitHub Actions or GitLab CI to a Microsoft Fabric `dev` workspace via Entra OIDC.
4. **Contribute**: Review the [Developer Contribution Guide](docs/Guides/developer-contribution-guide.md) before proposing a source adapter, transformation mapping, UI improvement, or deployment change.

---

## Documentation

Use the [documentation landing page](index.md) for role-based reading paths.

#### Start, assess, and operate

* [Getting Started](docs/Guides/getting-started.md)
* [User Guide](docs/Guides/user-guide.md)
* [Installation and Runtime Modes](docs/Guides/installation.md)
* [Fabric Capacity Planning](docs/Guides/capacity-planning.md)
* [Fabric CI/CD Setup](docs/Guides/fabric-ci-cd-setup.md)
* [Troubleshooting](docs/Guides/troubleshooting.md)

#### Develop and extend

* [Developer Contribution Guide](docs/Guides/developer-contribution-guide.md)
* [Building Source and Target Plugins](docs/Guides/building-plugins.md)
* [PyPI Packages and Publishing](docs/Guides/pypi-packages.md)
* [Acceptance Scenarios](specs/features/accelerator.feature)

#### Understand requirements and architecture

* [Business Requirements Document](docs/brds/fabric-etl-migration-accelerator-brd.md)
* [Pluggable Architecture Business Requirements](docs/Planning/pluggable-architecture-business-requirements.md)
* [System Architecture](docs/Architecture/system-architecture.md)
* [ADR-001: Source Adapters and Canonical ETL IR](docs/Architecture/ADR-001-etl-source-adapters.md)
* [Pluggable Architecture Analysis](docs/Planning/pluggable-architecture-analysis-and-approach.md)
* [ETL Modernization Foundation Implementation Plan](docs/Planning/modernization-foundation-implementation-plan.md)
* [Pluggable Architecture Implementation Plan](docs/Planning/pluggable-architecture-implementation-plan.md)
* [Accelerator Implementation Plan](docs/Planning/accelerator-implementation-plan.md)
* [Local Architecture Decisions](docs/Planning/local-architecture-decisions.md)

#### Review security, quality, and releases

* [Threat Model](docs/Security/threat-model.md) and [Security Policy](SECURITY.md)
* [Security Scan Results](docs/Quality/security-scan-results.md)
* [Audit Findings Disposition](docs/Quality/audit-findings-log.md)
* [Prototype UI Review](docs/Quality/prototype-ui-review.md)
* [Release Notes](docs/Release/release-notes.md)
* [Deployment Strategy](docs/Release/deployment-strategy.md)
* [Rollback Plan](docs/Release/rollback-plan.md)
* [Support](SUPPORT.md) and [Third-Party OSS Notice](NOTICE.md)

---

## Installation and Usage

See [Installation and Runtime Modes](docs/Guides/installation.md) for full workstation, headless CLI, and container instructions.

### Local Analyst Web UI & API

Build and start the loopback FastAPI + UI server directly from built `.whl` packages (`dist/*.whl` installed into `build\app-venv`):

```powershell
pwsh -NoProfile -File scripts\Start-LocalApp.ps1
```

Or run in editable developer mode:

```powershell
conda env create --file environment.yml
conda activate fabric-etl-migration-accelerator
python -m pip install -r requirements-editable.txt -e ".[dev]"
tool serve
```

The Conda file creates a minimal environment with Python 3.12.8 and pip.
Install the six workspace packages via `requirements-editable.txt` (including
the optional `etl-pricing-org` commercial discount plugin) so their editable
source and development dependencies are available. Update an existing Conda
environment after changing `environment.yml`:

```powershell
conda env update --file environment.yml --prune
python -m pip install -r requirements-editable.txt -e ".[dev]"
```

Open **`http://127.0.0.1:8050`**:

1. Choose **Alteryx**, **Informatica**, or an installed source plugin such as **Databricks**, then select files, an archive, or a local folder. Databricks intake accepts `.xlsx` inventories with any worksheet name, the required 20 job telemetry columns, and up to 1,000,000 data rows within the 500 MiB upload limit. Invalid rows (missing `job_name`, invalid or zero/negative timestamps, invalid workers, negative DBUs/cost, or unmapped/duplicate/unpriced VM SKUs) are auto-excluded and surfaced in the UI, CSV export (`GET /api/runs/{id}/source-capacity/invalid-rows.csv`), and offline dashboard ZIP, while incomplete rows are ignored. Built-in Azure Databricks VM resolution covers 1,239+ official VM SKUs plus constrained-vCPU variants and Azure pricing short display names. Each assessment scopes one source family at a time; switching source family clears the active file selection.
2. Review discovered and skipped items, then click **Confirm and assess** (runs against an immutable snapshot using four bounded file workers with cooperative cancellation and SQLite WAL recovery).
3. Use **Portfolio** (and the six-tab workflow drawer or **Technical Details** register, see [Prototype UI Review](docs/Quality/prototype-ui-review.md)) to inspect estate readiness, browse prior completed runs from **Recent Assessment Runs** or the sidebar selector, and export JSON/CSV reports or a self-contained **Offline Dashboard** ZIP. Assessment is static and never generates code, so Fabric targets, waves, and capacity show **Routing basis: static mapping** until the next step.
4. Use **Capacity Sizing** to review `Smoothed Minimum`, `Balanced`, and `Peak` Fabric F-SKU scenarios (`F2` through `F8192`). By default, pricing uses built-in **Azure Retail list pricing** (West Europe, USD, 0% organization discount). Visit **`/ui/admin/features`** to toggle optional capabilities (such as **Estimated Person Days** and **Organization Pricing Discounts**, both disabled by default) and customize organization pricing rates or discounts directly via the Admin UI or `GET/PUT/DELETE /api/admin/pricing`.
5. Switch to **Fabric Deployment** (or click **Open Fabric Deployment** from **Portfolio** / a workflow's **Fabric deployment** drawer tab). Opening it confirms each Fabric route with the compilers, once per run, and the portfolio figures update to **compiler-confirmed**. The Portfolio static-mapping banner disappears after confirmation. Then pick the target platform, generate Fabric definitions (`Dataflow Gen2`, `Fabric Notebook`, `Data Pipeline`), download ZIP packages (`generated-fabric-workflows/`), run dry-run validation, and dispatch GitHub Actions or GitLab CI. See [Stage separation](docs/Architecture/system-architecture.md#stage-separation).

### Windows Desktop Utility

Run the same local application in a native Windows WebView2 window:

```powershell
conda activate fabric-etl-migration-accelerator
python -m pip install -r requirements-editable.txt -e ".[desktop]"
tool desktop
```

Build the portable Windows package with
[`scripts/Build-DesktopApp.ps1`](scripts/Build-DesktopApp.ps1). See
[Installation and Runtime Modes](docs/Guides/installation.md) for executable,
data-location, WebView2, deployment-authentication, and security details.

### Command-Line Interface (CLI)

```powershell
tool preview .\alteryx-workflows
tool assess .\alteryx-workflows
tool targets
tool plugins
tool generate <completed-run-id> --target all --output generated-fabric-workflows
tool gc --dry-run
```

`assess` emits full assessment JSON and is static, so no compiler runs (`exit 1` if any workflow fails parsing; `exit 2` on input/configuration rejection). `targets` lists registered destination platforms (`fabric` ready plus fail-closed `databricks`, `synapse`, and `snowflake` placeholders). `plugins` lists installed source adapters, target providers, and per-plugin load results, and exits `1` if an installed plugin failed to load. `gc` applies the local retention policy to runs, snapshots, publications, and caches. `--target` accepts `dataflow`, `notebook`, `pipeline`, `both` (`dataflow` + `notebook`), or `all`. The CLI and API share `ACCELERATOR_STATE_DIR`, `ACCELERATOR_ARTIFACT_DIR`, `ACCELERATOR_PLUGIN_ALLOWLIST`, `ACCELERATOR_LOG_LEVEL`, `ACCELERATOR_LOG_FORMAT`, `ACCELERATOR_MODE`, `ACCELERATOR_ALLOWED_HOSTS`, `ACCELERATOR_ALLOW_LOCAL_FILESYSTEM`, `ACCELERATOR_API_TOKEN`, and `ACCELERATOR_WORKER_CONCURRENCY`; see [Environment Variables](docs/Guides/installation.md#environment-variables).

`GET /api/runs?limit=50&offset=0` lists runs newest-first without deserializing full assessment payloads, and `GET /livez` / `GET /readyz` expose process liveness and SQLite + plugin readiness probes. `POST /api/runs/{id}/targets/fabric/evaluate` confirms Fabric routing with the compilers, and `GET /api/runs/{id}` reports `routing_basis` (`static_mapping` or `compiler_confirmed`). `generate` (which also accepts `write_plan=false` for single-target writes) and every route that builds an artifact tree confirm it first, and `tool generate` does too. `POST /api/runs/{id}/jobs` queues one target (`notebook`, `dataflow`, or `pipeline`) and caches candidates without writing files. It does not confirm routing, and it is not exposed in the portal or as a CLI command. Synchronous `POST /api/runs/{id}/generate` and `tool generate` still write artifacts. See the [User Guide](docs/Guides/user-guide.md#step-4-generate-artifacts-and-dispatch-cicd).

### Modular PyPI Packages & Stateless CLIs

The repository is structured as a multi-package Python monorepo producing independent wheels with minimal runtime dependencies (`pydantic` and `defusedxml` only):

* `packages/etl-migration-core` (`etl-migration-core`): Canonical ETL IR, secure discovery, built-in source adapters, built-in Azure Retail list pricing, and plugin SPI (`etl_migration.sources`, `etl_migration.targets`, and `etl_migration.pricing` entry points).
* `packages/etl-portfolio-assessment` (`etl-portfolio-assessment`): Target-neutral assessment engine and stateless `etl-assess` CLI (`etl-assess preview|assess|evidence <path>`).
* `packages/etl-source-databricks` (`etl-source-databricks`): Databricks Excel telemetry source plugin with invalid-row auto-exclusion, 1,239+ official Azure Databricks VM catalog, and observed-period Fabric Spark capacity sizing (v1.3.0).
* `packages/etl-target-fabric` (`etl-target-fabric`): Microsoft Fabric provider, F-SKU capacity model, M/PySpark/Pipeline compilers, artifact writer, and stateless `etl-fabric` CLI (`etl-fabric evaluate|compile <path>`).
* `packages/etl-pricing-org` (`etl-pricing-org`, optional `org-pricing` extra): Pluggable organization commercial discount provider applied over built-in Azure Retail list pricing when **Organization Pricing Discounts** is enabled.

See [PyPI Packages and Publishing Guide](docs/Guides/pypi-packages.md), [Building Source and Target Plugins](docs/Guides/building-plugins.md), and the [pluggable solution architecture diagram](docs/Architecture/arch-02-pluggable-solution-architecture.vsdx.fig.png).

### Container Runtime (Server Mode and Local Loopback)

The multi-stage `Dockerfile` runs as non-root `USER accelerator`, includes a `/health` `HEALTHCHECK`, and defaults to hardened `server` mode (`ACCELERATOR_MODE=server`, `ACCELERATOR_ALLOW_LOCAL_FILESYSTEM=false`) where `/api/*` requires Bearer authentication:

```powershell
docker build -t fabric-etl-accelerator:1.0.0 .

# Hardened server mode (API clients pass Authorization: Bearer <token>; local filesystem disabled)
docker run --rm -p 127.0.0.1:8050:8050 -v fabric-etl-state:/data `
  -e ACCELERATOR_API_TOKEN="<strong-random-token>" `
  fabric-etl-accelerator:1.0.0

# Local loopback browser UI mode
docker run --rm -p 127.0.0.1:8050:8050 -v fabric-etl-state:/data `
  -e ACCELERATOR_MODE=local `
  fabric-etl-accelerator:1.0.0
```

> **Important:** In `server` mode, `/api/*` fails closed (`503`) unless `ACCELERATOR_API_TOKEN` is set, and `/health`, `/livez`, and `/readyz` remain reachable for probes. Set `ACCELERATOR_ALLOWED_HOSTS` when accessing the container through a non-localhost hostname. UNC paths, symlinks, and reparse points are always rejected.

### Fabric Workspace Deployment (FEMA)

The workspace installer creates or reuses a `FEMA` folder, Lakehouse, Fabric
Runtime 2.0 Environment, four decoupled library wheels, the
[portfolio assessment notebook](notebooks/fabric-portfolio-assessment.ipynb)
plus three source-family wrapper notebooks (Alteryx, Informatica, Databricks),
and ten initialized `etl_*` Delta tables. It does not create a Fabric semantic
model, Power BI reports, or Fabric App unless requested.

Validate the core workspace deployment without changing Fabric:

```powershell
pwsh -NoProfile -File scripts\Deploy-FabricWorkspace.ps1 `
  -WorkspaceName "<workspace-name>" `
  -DryRun
```

Deploy the core workspace with optional Fabric-hosted BI artifacts (Direct Lake
semantic model plus both dedicated Power BI reports: the 5-page `ETL Migration
Assessment` report for Alteryx and Informatica and the 3-page `Databricks
Migration Assessment` report for Databricks):

```powershell
pwsh -NoProfile -File scripts\Deploy-FabricWorkspace.ps1 `
  -WorkspaceName "<workspace-name>" `
  -UseBrowserLogin `
  -IncludeSemanticModel `
  -IncludeFabricReport
```

`-IncludeFabricReport` requires `-IncludeSemanticModel`. Re-running the command
updates managed definitions while preserving Lakehouse data.

Deploy the Fabric App separately after the workspace items exist:

```powershell
pwsh -NoProfile -File scripts\Deploy-FabricApp.ps1 `
  -WorkspaceName "<workspace-name>" `
  -UseBrowserLogin
```

The Fabric App currently requires an existing Fabric semantic model. Sign in
to Rayfin before a live deployment.

Generate native Power BI Desktop projects that use DirectQuery to the Fabric
SQL analytics endpoint:

```powershell
pwsh -NoProfile -File scripts\New-PowerBIDesktopProject.ps1 `
  -SqlEndpoint "<server>.datawarehouse.fabric.microsoft.com" `
  -DatabaseName "ETL_Migration_Assessment_Lakehouse"
```

The output under `dist\directquery-desktop` contains a local semantic model and
both reports (`ETL Migration Assessment.pbip` and `Databricks Migration
Assessment.pbip`) with `byPath` bindings. `powerbi-report-author` validation is
optional; pass `-RequireValidation` when it must be available.

The full installer reuses a complete set of package wheels from `dist/` and
builds only when required wheels are missing. Add `-RebuildWheels` after Python
source changes to refresh the cache. Use `-SkipWheelBuild` to require existing
wheels, or `-WheelPath "<wheel-directory>"` to supply a prebuilt set; neither
can be combined with `-RebuildWheels`.

To build a self-contained bundle for the in-Fabric [`Deploy_FEMA.ipynb`](notebooks/Deploy_FEMA.ipynb) installer:

```powershell
python -m pip wheel --no-deps --wheel-dir dist ./packages/etl-migration-core ./packages/etl-portfolio-assessment ./packages/etl-source-databricks ./packages/etl-target-fabric .
node scripts\build-fema-bundle.mjs --require-wheel
```

See [Installation and Runtime Modes](docs/Guides/installation.md) for workspace cleanup notes, `-CreateWorkspace` options, and manual component setup.

### Local Development & Verification

```powershell
conda activate fabric-etl-migration-accelerator
ruff check src packages tests examples
mypy
pytest --cov-fail-under=80
python -m pip install pip-audit
pip-audit --strict --skip-editable

Set-Location apps\etl-migration-assessment-app
npm run lint
npm test
```

---

## Compiler and Deployment Boundaries

- **Alteryx Designer**:
  - **Dataflow Gen2**: Compiles linear and multi-branch DAGs (`InputData`, `DbFileInput`, `TextInput`, `Select`, `Filter`, `Formula`, inner `Join`, `Union`-by-name, `CrossTab` Sum, and multiple terminal outputs). Preserves `ToolContainer` nesting as Fabric `queryGroups` (`parentId` / `queryGroupId`), folds sequential single-branch chains into `let ... in` steps, and sets `computeEngineSettings.allowFastCopy: false` and `loadEnabled: false` across all queries by default.
  - **Fabric Notebook (PySpark)**: Additionally compiles `Sort`, grouped `MultiRow` running totals, `Summarize` (`Sum`/`Count`), field arithmetic, `IIF`, and multiple outputs using semantic annotation variable names and documented source-binding cells.
  - **Mixed Bundles**: Workflows requiring both Dataflow Gen2 and Fabric Notebook emit a three-item bundle (`dataflow-create-item.json`, `notebook-create-item.json`, `pipeline-create-item.json`) sequencing `RefreshDataflow` → `TridentNotebook`.
- **Informatica PowerCenter & IDMC**:
  - **PowerCenter**: Recognizes standalone and zipped `powrmart.dtd` XML (entity expansion forbidden), links reusable and workflow-nested sessions to mappings, and compiles `Source`, `Source Qualifier`, `Filter`, bounded `Expression` (pass-through, trim, date parse/validation, arithmetic, literals, `IIF`, timestamps, file-path parsing), `Router` output/default groups, and `GROUPBY` `Aggregator` stages to Dataflow Gen2 or PySpark Notebooks (`SqlTransformBindings` / `transform_bindings` for custom SQL, Lookup Procedures, Java/custom transforms, and Update Strategy).
  - **IDMC**: Parses IDMC export packages (`.DTEMPLATE`, `.MTT`, `.TASKFLOW`) and compiles taskflow orchestration to Fabric Data Pipelines when multi-step orchestration is required.
- **Explicit Scaffolds & Readiness**: Generated items carry `generated_unvalidated` status (`deployable_definition` indicates structural validity, not semantic parity or bound credentials). Unsupported tools, macros, or multi-mapping workflows emit `*-diagnostics.json` scaffolds only and are excluded from `deployment-plan.json` and `*-create-item.json` envelopes. See [Implementation Plan](docs/Planning/accelerator-implementation-plan.md) and [Local Architecture Decisions](docs/Planning/local-architecture-decisions.md).

---

## CI/CD Deployment

See the [Fabric CI/CD Setup Guide](docs/Guides/fabric-ci-cd-setup.md) and [Deployment Strategy](docs/Release/deployment-strategy.md) for full configuration.

- **GitHub Actions** (`.github/workflows/`) and modular **GitLab CI** ([`.gitlab-ci.yml`](.gitlab-ci.yml) + `.gitlab/ci/`) support Development deployment, Deployment Pipeline provisioning, and governed Test/Production promotion. Both use protected environments, serialized Fabric operations, and the shared PowerShell deployment/ALM scripts.
- **Microsoft Entra OIDC Federation**: Configure `AZURE_CLIENT_ID` and `AZURE_TENANT_ID` with Workload Identity Federation (`id-token: write` / `AZURE_FEDERATED_TOKEN_FILE`); `AZURE_CLIENT_SECRET` is optional fallback only. Supply `FABRIC_WORKSPACE_ID` at dispatch time.
- **Runner Policy**: Standard CI jobs (`azure-pipelines.yml` and optional GitHub Actions CI) enforce Ruff, strict mypy, pytest (`>=80%` coverage), isolated wheel checks, PowerShell/Node script syntax validation, Linux container build + `/health` smoke test, `pip-audit`, and an entry-point check that installs the example plugins as real distributions. Jobs default to `["self-hosted", "Windows", "X64"]` for Microsoft EMU compatibility and can target organization runner groups via `vars.CI_RUNNER_LABELS` (and `vars.LINUX_CI_RUNNER_LABELS` for `linux-container`). The deployment workflows read `vars.DEPLOY_RUNNER_LABELS` (same default) so the runners that hold Fabric credentials can be a separate, trusted pool.
- **Dispatch-Only Backend Integration**: Configure `GITHUB_AUTH_MODE=github-app` (`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `GITHUB_ALLOWED_REPOSITORIES`) or `GITLAB_BASE_URL` / `GITLAB_TOKEN` / `GITLAB_ALLOWED_PROJECTS`. Neither integration mutates repository files or reads external logs.
- **Saved-Query Validation**: Because Fabric rejects SPN-triggered Dataflow refresh (`SPNBasedRefreshNotAllowed`), live runs verify definition readback and validate load-enabled queries via `executeQuery` when runtime-ready (or report `BindingsRequired`).

---

## Security Boundary

- **Untrusted Archive & XML Limits**: Enforces caps of `10,000` archive entries, `2 GiB` expanded size (`100 MiB` browser upload), `100 MiB` per workflow, `100:1` compression ratio, one nested `.yxzp` level, `64` XML nesting levels, and `100,000` XML elements.
- **Redacted Evidence & Exports**: `GET /api/runs/{id}/evidence` withholds credential-bearing expressions, and CSV exports defuse spreadsheet formulas. Managed state lives in `.accelerator/` (SQLite WAL with 5-minute lease recovery) outside Git and Docker build contexts.
- Full STRIDE analysis and SDL controls are documented in [Threat Model](docs/Security/threat-model.md) and [`SECURITY.md`](SECURITY.md).

---

## Support

- **Documentation & Troubleshooting**: Check [Troubleshooting](docs/Guides/troubleshooting.md), [Getting Started](docs/Guides/getting-started.md), and [Fabric CI/CD Setup](docs/Guides/fabric-ci-cd-setup.md).
- **Bugs & Enhancement Requests**: Open an issue in this repository using synthetic reproduction fixtures only (never attach customer workflows, tenant/workspace GUIDs, or real data).
- **Chrysalis Portal Feedback**: Submit asset ratings, reuse questions, and realized-value feedback on the asset page in [Chrysalis](https://portal.chrysalis.ms). See [`SUPPORT.md`](SUPPORT.md) for full details.

---

## Contribute

This accelerator follows Microsoft **InnerSource** principles—contributions from field architects, data engineers, and delivery consultants across Microsoft are welcome (including new Alteryx tool compilers, Informatica transformation mappings, Fabric CI/CD enhancements, and documentation improvements).

All contributions use an issue-first, pull-request-reviewed workflow with mandatory synthetic-only test fixtures (`>=80%` Python coverage, strict typing, zero customer data). Read the [Developer Contribution Guide](docs/Guides/developer-contribution-guide.md) for repository content structure, required tooling, and step-by-step PR guidelines.

---

## Core Team

| Name | GitHub / Contact | Focus Areas |
| --- | --- | --- |
| **Chander kant Sharma** | `@chandsharma_microsoft` (`chandsharma@microsoft.com`) | Principal Architecture, Canonical ETL IR, Alteryx & Informatica Compilers, Fabric CI/CD & Governance |

---

## Acknowledgements

- Built for Microsoft Industry Solutions Delivery (ISD) and MCAPS data modernization engagements moving legacy ETL estates to **Microsoft Fabric**.
- Open-source runtime and build libraries used by this accelerator (`FastAPI`, `Jinja2`, `HTMX`, `Pydantic`, `defusedxml`, `Typer`) are attributed in [`NOTICE.md`](NOTICE.md).

---

## Scope

- **Visibility & Reuse Scope**: **Microsoft Internal Only** (`Internal Only = Yes` in Chrysalis). Available for internal consumption, adaptation, and InnerSource collaboration by authorized Microsoft employees within Microsoft EMU (`mcaps-microsoft`) and Chrysalis.
- **External Distribution**: Must not be published externally or open-sourced without explicit Microsoft Legal and OSPO approval (`https://aka.ms/ospo`).
