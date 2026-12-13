---
title: User Guide
description: Complete end-to-end user guide for assessing ETL estates, modeling Fabric capacity, generating Fabric artifacts, and deploying via CI/CD
ms.date: 2026-12-08
ms.topic: how-to
---

## Overview

The **Microsoft Fabric ETL Migration Accelerator (FEMA)** provides deterministic discovery, target-neutral portfolio assessment, Microsoft Fabric code generation, F-SKU capacity sizing, and secretless CI/CD deployment for legacy ETL estates.

Supported source formats:

* Alteryx Designer workflows, macros, analytic apps, and packages (`.yxmd`, `.yxmc`, `.yxwz`, `.yxzp`)
* Informatica PowerCenter repository XML exports (`powrmart.dtd` standalone or zipped)
* Informatica Intelligent Data Management Cloud (IDMC) export ZIP archives and extracted manifest directories (`.DTEMPLATE`, `.MTT`, `.TASKFLOW`)
* Azure Databricks job inventory workbooks (`.xlsx`) using the separately installed `etl-source-databricks` plugin and required job telemetry columns, with any worksheet name

Registered destination targets:

* Microsoft Fabric (implemented: target-fit evaluation, F-SKU capacity sizing, Dataflow Gen2, PySpark Notebook, Data Pipeline, and dry-run planning)
* Azure Databricks, Azure Synapse Analytics, and Snowflake (roadmap placeholders; installing a provider alone does not integrate generation and deployment into the local portal)

For local path-based intake, an extracted IDMC export is copied into a durable snapshot.
Directory entry and size limits apply, and linked entries are rejected. A changed snapshot
must be reviewed again.

> [!IMPORTANT]
> The accelerator never executes imported source workflows, scripts, or SQL statements. Every generated artifact carries `generated_unvalidated` status until required source/destination bindings are wired and independent semantic parity is verified.

## Choose your runtime mode

| Mode | Best suited for | Required runtime | Entry point |
| :--- | :--- | :--- | :--- |
| Fabric-native FEMA workspace | Portfolio leadership BI, shared workspace intake, Spark Delta persistence | Microsoft Fabric workspace (Runtime 2.0) | Fabric Analyst App (`fema-etl-migration-app`) and Power BI Report |
| Power BI Desktop DirectQuery | Local semantic-model and report authoring over Fabric SQL | Power BI Desktop + Lakehouse SQL analytics endpoint | Generated `ETL Migration Assessment.pbip` |
| Local Analyst Web UI and Desktop | Full interactive assessment, graph inspection, code preview, and GitOps dispatch | Python 3.12+ (`pip`, FastAPI + Jinja2 + HTMX) | `tool serve` or `tool desktop` |
| Modular Python CLIs (`etl-assess`, `etl-fabric`) | Headless CI pipelines, single-asset inspection, future IDE integrations | Python 3.12+ + core/target wheels | `etl-assess` and `etl-fabric` |
| Offline browser utility | Air-gapped portfolio triage without Python or server setup | Modern Edge or Chrome | `apps/portable/alteryx-portfolio.html` |

See [Installation and Runtime Modes](installation.md) for deployment commands and container instructions.

## Workflow 1: Fabric-native FEMA workspace

Deploy the FEMA data stack into a Microsoft Fabric workspace using
[Deploy-FabricWorkspace.ps1](../../scripts/Deploy-FabricWorkspace.ps1) or the
in-Fabric [Deploy_FEMA.ipynb](../../notebooks/Deploy_FEMA.ipynb) notebook. Add
the optional semantic model and report switches when Fabric-hosted BI is
required, then deploy the Fabric App separately with
[Deploy-FabricApp.ps1](../../scripts/Deploy-FabricApp.ps1). All managed items
are organized inside the `FEMA` workspace folder.

### Stage and assess workflows in Fabric

1. Open the deployed Fabric Analyst App (`fema-etl-migration-app`) from your Fabric workspace.
2. Choose **Alteryx**, **Informatica**, or **Databricks**, then select one
   intake method:
   * Upload individual files, up to 10 MiB per file and 100 MiB per batch.
   * Upload a browser folder while preserving its nested paths.
   * Import a direct SharePoint folder URL through the Fabric App identity.
   * Select an existing path under the Lakehouse `Files` root.
3. Review the staged scope. Apply optional batch defaults or workflow-specific
   Business Domain and Owner overrides keyed by staged path, native workflow
   ID, or Databricks job name.
   The Fabric App passes the selected source family to the parameterized core
   notebook. Manual notebook users can instead open the dedicated Alteryx,
   Informatica, or Databricks wrapper notebook.
4. Start the assessment job. The app triggers `ETL Migration Assessment`
   (`notebooks/fabric-portfolio-assessment.ipynb`) on Spark Runtime 2.0 using
   the lightweight `etl-migration-core`, `etl-portfolio-assessment`,
   `etl-source-databricks`, and `etl-target-fabric` wheels.
5. When the notebook finishes, it persists ten `etl_*` Delta tables in
   `ETL_Migration_Assessment_Lakehouse` (including `etl_source_capacity` and
   `etl_source_capacity_excluded` linked by `SourceCapacityKey`), sets
   `IsLatestCompletedRun = true` on the new run, and triggers a Direct Lake
   framing refresh on `ETL Migration Assessment Model`.

Uploading, importing, and starting or cancelling a run require your Fabric App
caller ID to be listed in the `ASSESSMENT_OPERATOR_IDS` app secret; ask an
administrator to add the caller ID shown on the deployment page. A run can be
monitored and cancelled only by the user who started it, and each user can start
at most 10 runs per 10 minutes. A deployment confirmation dispatches once;
preview again to dispatch again.

SharePoint import in the Fabric App uses application authentication, not the
local Azure CLI browser flow. Grant the Fabric App item identity Microsoft
Graph `Sites.Selected` application permission and a read grant on each allowed
SharePoint site. Paste a direct root-site, `/sites/`, or `/teams/` folder URL;
sharing links such as `/:f:/` are rejected because they bypass the site-scoped
trust boundary.

### Review the Power BI leadership reports

When deployed with `-IncludeSemanticModel -IncludeFabricReport`, the workspace
contains two dedicated Power BI reports backed by the shared Direct Lake
semantic model (`ETL Migration Assessment Model`):

1. `ETL Migration Assessment` (5 pages, scoped to Alteryx and Informatica via a
   report-level filter excluding Databricks):
   * Executive Summary displays latest-run KPIs, platform distribution, complexity bands, and recommended Fabric targets. Use the **Assessment Run** slicer to switch across historical runs.
   * Wave Plan organizes assets into **Wave 1** through **Wave 4** using technical complexity and the planned implementation route.
   * Blockers & Risks surfaces unsupported tools, manual redesign candidates, macro/package dependencies, and parser findings.
   * Fabric Capacity estimates CU-seconds per run, monthly CU-hours, `Smoothed Minimum`, `Balanced`, and `Peak` F-SKUs, and Azure Retail list monthly capacity prices for Alteryx and Informatica workloads.
   * Run History tracks Alteryx and Informatica assessment runs over time (`RunId`, timestamp, workflow counts, and failure counts).
2. `Databricks Migration Assessment` (3 pages, dedicated to Azure Databricks
   telemetry assessments):
   * Databricks Capacity compares observed-period Fabric Spark F-SKU sizing (`Smoothed Minimum`, `Balanced`, `Peak`, and `Base-Fit`), CU demand profiles, monthly compute costs (Fabric monthly vs. Databricks observed PAYG/1Y/3Y using built-in Azure Retail list pricing by default or organization net pricing when enabled in the notebook), and VM catalog coverage.
   * Databricks Data Quality reports auto-excluded invalid rows, ignored incomplete rows, manual `RunSettings` exclusions, validation root causes by reason and VM SKU, and the source-row remediation register.
   * Databricks Run History tracks Databricks assessment runs over time (`RunId`, timestamp, valid/invalid run counts, and failure counts).

### Choose Direct Lake or Power BI Desktop DirectQuery

The deployed FEMA workspace uses a Fabric-hosted Direct Lake semantic model.
Direct Lake models must exist in Fabric before Power BI Desktop can connect to
them. Power BI Desktop cannot load the generated Direct Lake TMDL as a local
`byPath` model.

Use the DirectQuery project when you want to create and publish the semantic
model and reports from Power BI Desktop:

```powershell
pwsh -NoProfile `
  -File scripts\New-PowerBIDesktopProject.ps1 `
  -SqlEndpoint "bzz7mf3ncmce5ovoqo4brjwqi4-ctn7lkrvszkejfme6ehmqskeqm.datawarehouse.fabric.microsoft.com" `
  -DatabaseName "ETL_Migration_Assessment_Lakehouse"
```

The generator writes complete local projects under `dist\directquery-desktop`:

* `ETL Migration Assessment.pbip`
* `Databricks Migration Assessment.pbip`
* `ETL Migration Assessment Model.SemanticModel`
* `ETL Migration Assessment.Report`
* `Databricks Migration Assessment.Report`

The semantic model contains ten `Sql.Database` partitions using
`mode: directQuery`. Both reports use local `byPath` references to the sibling
semantic model.

Open either `.pbip` file in Power BI Desktop, authenticate to the SQL analytics
endpoint with your organizational account, verify the model and report, and
then select **Home > Publish**.

Use [Fabric Semantic Model and Report Deployment](manual-fabric-deployment.md)
when deploying the Direct Lake TMDL and PBIR definitions separately through
Fabric APIs instead.

## Workflow 2: Local Analyst Web UI and Windows Desktop

Build and start the loopback service directly from the built `.whl` packages (`scripts\Start-LocalApp.ps1`), or run in editable developer mode:

```powershell
pwsh -NoProfile -File scripts\Start-LocalApp.ps1
```

Open `<http://127.0.0.1:8050>` in your browser. Build the packaged Windows
application with `scripts\Build-DesktopApp.ps1` when a native WebView2 window
is required.

### Step 1: Preview and confirm intake

1. Open **New assessment** and pick **Alteryx**, **Informatica**, or
   **Databricks**. Source-family selection is required.
2. Choose a local file or folder, upload files or an archive, or paste a direct
   SharePoint folder URL from the root site, `/sites/`, or `/teams/`.
   SharePoint intake reads the folder recursively through SharePoint REST and applies the same
   10,000-entry, 100 MiB-per-file, and 2 GiB aggregate bounds as local
   discovery.
3. Review the pre-run discovery summary showing accepted candidates, SHA-256 deduplicated skips, and any rejected paths (UNC paths, symlinks, and ZIP-bomb violations are blocked).
4. Click **Confirm and assess** to start a durable SQLite WAL run. The scheduler
   processes up to four workflows concurrently and supports lease recovery across
   restarts. Cancellation stops additional scheduling when observed; it does not
   interrupt a parser already running.

SharePoint intake uses an Entra public-client registration with the SharePoint
delegated `AllSites.Read` permission and a `http://localhost` redirect. Set its
application ID as `SHAREPOINT_CLIENT_ID` in the local `.env` file. The first
import opens your default browser for Microsoft sign-in and consent. It does
not require `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, or `AZURE_CLIENT_SECRET`.
Later imports in the same application process reuse the in-memory MSAL token
cache.

Open the folder in SharePoint and copy its browser address. Root-site library
views such as `Shared Documents/Forms/AllItems.aspx?id=...` are supported, as
are direct `/sites/` and `/teams/` folder addresses. Do not use a **Share** /
**Copy link** URL containing `/:f:/`; the local importer rejects sharing tokens
before authentication. The signed-in user must already be able to read the
folder. The importer does not change permissions.

On failure, the portal reports the SharePoint REST stage, HTTP status, service
code, redacted message, and request ID when provided. Use those details to
diagnose an invalid path or permission failure.

Databricks intake accepts any worksheet name. The inventory worksheet must have
these first 20 columns in order:

```text
job_name, dbus, cost_usd, start_time, end_time,
max_driver_cpu_usage, avg_driver_cpu_usage, max_driver_mem_usage,
max_driver_mem_swap, driver_net_write, driver_net_read, driver_node_type,
max_workers, avg_workers, max_cpu_usage, avg_cpu_usage,
max_worker_mem_usage, max_worker_mem_swap, worker_net_write, worker_net_read
```

Inventory discovery skips worksheets without these columns. If multiple
worksheets match, the parser prefers a matching `Job Inputs` or `Job Inputs2`
worksheet for compatibility with existing workbooks, then uses workbook order.
The actual selected worksheet name is preserved in inventory metadata and
source locations.

Inventories support up to **1,000,000 non-empty data rows**, excluding the header.
Workbooks and browser uploads support up to **500 MiB**, within the 2 GiB
expanded-archive safety limit. Worksheets and shared strings are streamed
incrementally, job metrics are aggregated as rows arrive, and capacity uses
event-based overlap calculations. Sizing telemetry is stored in a compact
column-indexed representation; existing cached inventories using dictionary-form
telemetry remain supported.

Repeated `job_name` rows are preserved for observed-period concurrency and
capacity sizing, then grouped into portfolio assets. Invalid telemetry rows
(missing `job_name` with data present, unparseable/negative/date-only
timestamps, zero/negative duration, invalid worker counts, negative DBUs/cost,
duplicate `RunSettings` keys, or unrecognized/duplicate/unpriced VM SKUs) are
auto-excluded and contribute zero DBUs, cost, CU-hours, and VM allocations.
Incomplete input rows awaiting data are ignored without triggering warnings.
Built-in VM resolution covers 1,239+ official Azure Databricks VM SKUs
(including legacy `Dv2`/`DSv2` exact vCPU counts, constrained-vCPU SKUs, and
Azure pricing display names such as `D4ads v5`); valid SKUs missing from the
active pricing sheet remain included in capacity sizing and are surfaced in the
partial-pricing notice. The plugin calculates `Smoothed Minimum`, `Balanced`,
and `Peak` scenarios using built-in public Azure Retail list pricing by default
(or organization net pricing when **Organization Pricing Discounts** is enabled
in `/ui/admin/features`). Because the inventory contains telemetry rather than
the Databricks task graph, each job is assessed conservatively as **Manual
rework** in **Wave 4**. The workbook is never executed.

Business domain is optional. Databricks workbooks can add a
`business_domain` column after the required 20 columns. Any source can instead
include an adjacent `business-domain-map.csv` with exactly:

```csv
workflow_path,business_domain
orders,Sales
ledger,Finance
```

Mappings can use the full workflow path, native ID, or Databricks job name and
override source-provided domains. Missing values appear as **Unassigned**. The
global Business Domain selector filters Portfolio, Workflows, Migration Plan,
and Capacity Sizing; capacity is recalculated from only the selected domain.
After Preview, the review table also allows optional per-workflow Business
Domain and Owner values before **Confirm and Assess**. These assignments are
stored with the assessment run and do not modify the source workbook or
workflow files.

A selection containing assets outside the chosen source family is rejected.
External source and target plugins still load, and `tool plugins` and
`GET /api/plugins` report their status. A run created through the API from an
external plugin source opens in a target-neutral workspace that shows source
facts and manual-review findings.

The remaining inspection steps apply to all three source families. Databricks
capacity results and auto-excluded invalid rows appear in **Capacity Sizing**
(with **Export Source Capacity JSON** and **Export Invalid Rows CSV**), in the
offline dashboard ZIP (`data/source-capacity.json`, `data/databricks-invalid-rows.csv`,
and the offline Capacity tab), in the Fabric App, and in Lakehouse Delta tables
`etl_source_capacity` and `etl_source_capacity_excluded`. Fabric code
generation, dry-run deployment, and CI dispatch remain unavailable for
Databricks because the workbook does not contain executable task definitions.
Technical Details is also hidden because the telemetry workbook does not
contain parsed tools, expressions, dependencies, endpoints, or workflow
connections. Workflow details provide a provisional notebook-first Fabric
Design based on the assumption that most job logic runs in Databricks
notebooks; it lists the additional evidence required before implementation.
Existing Alteryx and Informatica behavior is unchanged.

### Step 2: Inspect the portfolio and 6-tab workflow drawer

1. Open **Portfolio** to filter assessed workflows by platform, complexity band, target component, or migration wave (**Wave 1** through **Wave 4**), export assessment JSON/CSV reports, or click **Open Fabric Deployment** when ready to generate target code.

   Portfolio assessment is static: it never generates code. Until you open **Fabric Deployment**, the Fabric target, wave, and remaining effort come from the support matrix, and a banner on **Portfolio**, **Workflows**, **Migration Plan**, and **Capacity Planning** reads **Routing basis: static mapping**. Opening **Fabric Deployment** asks the compilers to confirm each route. Those figures then update and the Portfolio banner disappears. Complexity, tool counts, and findings do not change. Expect the confirmed view to be stricter. For the synthetic sample estate, a workflow the support matrix maps to Dataflow Gen2 can be downgraded to **Manual rework**.

   Select **Download Offline Dashboard** to save a ZIP containing a
   self-contained `index.html`, assessment JSON, workflow CSV, capacity JSON,
   and usage instructions. Extract the ZIP and open `index.html` in a modern
   browser. The dashboard makes no network requests and supports portfolio
   metrics across Overview, Workflows, Migration Waves, and Capacity tabs. It
   includes leadership readiness, wave sequencing and effort, capacity
   scenarios, distribution charts, workflow search and filters, per-workflow
   drill-downs, printing, and PDF export.
2. Open **Workflows** and select any workflow row to open its six-tab inspection drawer:
   * **Summary** tab showing complexity score, recommended target, remaining effort, source metadata, and graph evidence
   * **Source Workflow** tab showing the source graph, tool mapping, dependency references, and material workflow components
   * **Fabric design** tab showing the recommendation rationale, target architecture interpretation, supporting components, and implementation approach
   * **Risk assessment** tab showing static review priorities, unmapped tools, and priority findings
   * **Validation** tab listing functional parity, operational acceptance, and cutover checklists
   * **Fabric deployment** tab showing readiness metadata, workflow bundle download, and a **Continue to Fabric Deployment** handoff button that opens the dedicated deployment tab with that workflow preselected. The drawer does not preview generated code; generate and inspect code on the **Fabric Deployment** page.
3. Use **Technical Details** to search across full tool, endpoint, and dependency registers and export formula-safe CSV files.

### Step 3: Model Fabric capacity and configure feature toggles

Open **Capacity Sizing** (see [Fabric Capacity Planning](capacity-planning.md)) to adjust operational assumptions such as refresh interval, source rows per run, Spark vCores, target utilization, and Spark billing mode (`capacity` vs `autoscale`). The calculator produces **Smoothed Minimum**, **Balanced**, and **Peak** F-SKU scenarios (`F2` through `F8192`) and shows monthly PAYG and one-year reserved prices through F2048 using built-in Azure Retail list pricing by default. Capacity follows Fabric routing, so it is computed from the static mapping until the route is confirmed and is recalculated when you confirm it. Your saved inputs are kept.

You can switch between prior completed runs at any time from **Recent Assessment Runs** on the **New assessment** page (`Open`) or from the sidebar run selector.

Visit **`/ui/admin/features`** (Feature Administration) to toggle optional workspace capabilities persisted in SQLite:

* **Estimated Person Days** (`estimated_person_days`, disabled by default) shows or hides effort-day metrics and columns across Portfolio, Workflows, Migration Plan, and exports.
* **Organization Pricing Discounts** (`org_pricing_discounts`, disabled by default) activates pluggable organization commercial discounts from `etl-pricing-org` over built-in Azure Retail list pricing. The same admin page provides a persistent **Organization Pricing Discounts** editor (`POST /ui/admin/pricing`, `POST /ui/admin/pricing/reset`, and REST API `GET/PUT/DELETE /api/admin/pricing`) to customize Fabric CU-month PAYG/1Y RI rates, Databricks DBU discount, VM PAYG discount, VM 1Y/3Y RI discount, or reset back to the plugin defaults.
* Optional tab and intake visibility toggles (`capacity_planning`, `fabric_deployment`, `technical_details`, `offline_dashboard`, `migration_plan`, plus `sharepoint_folder_intake` and `feature_administration_link`, both disabled by default).

### Step 4: Generate artifacts and dispatch CI/CD

Opening **Fabric Deployment** starts the Fabric fit stage, once per run, and shows a status line while it runs. A failure appears as an error and is retried the next time you open the tab. The API equivalent is `POST /api/runs/{run_id}/targets/fabric/evaluate`. It is idempotent and reads only the stored static assessment. `GET /api/runs/{run_id}` reports the result as `routing_basis`: `static_mapping` before the fit and `compiler_confirmed` after it. Confirmation is also applied automatically by every route that builds an artifact tree (`generate`, previews, package downloads, publications, and deployment planning) and by `tool generate`, because those use the confirmed target components. Generation jobs and the per-workflow candidates route do not.

Assessment exports (`GET /api/runs/{run_id}/export`) keep their file formats and carry the basis in the `X-Routing-Basis` response header. A confirmed fit is used only while the compiler, rules, and support-table versions that produced it are still installed. After an upgrade the run reads as `static_mapping` again until you open **Fabric Deployment** again. A run assessed by an earlier release is shown as it was stored.

`tool assess` and `etl-assess` are static. The Fabric-native notebook confirms routing during its run.

1. Open the **Fabric Deployment** tab in the sidebar, verify **Microsoft Fabric** is selected in **Destination Platform** (roadmap placeholders for Azure Databricks, Azure Synapse Analytics, and Snowflake are shown as disabled), and click **Generate Recommended Code** (or expand the override options to generate `Fabric Notebook`, `Dataflow Gen2`, or `Data Pipeline` code) to compile the definitions, write them to `generated-fabric-workflows/` (in local and desktop modes), and review the generated code and scaffolds on the page, or download target/workflow ZIP packages. You can also generate definitions via CLI:

   ```powershell
   tool generate <completed-run-id> --target all --output generated-fabric-workflows
   ```

   The local API can also queue one target without writing files. This path is
   not in the portal and has no CLI command. `target` must be `notebook`,
   `dataflow`, or `pipeline`. It does not accept `both` or `all`.

   * `POST /api/runs/{run_id}/jobs?target=notebook` returns `202` and a queued job.
   * `GET /api/runs/{run_id}/jobs` lists that run's jobs. Poll until the job is `completed` or `failed`, then read its `error` field if it failed.
   * `GET /api/runs/{run_id}/workflows/{index}/candidates?target=notebook` returns one workflow. The index is zero-based in the confirmed snapshot.

   A completed job includes candidates and does not update
   `generated-fabric-workflows`. `POST /api/runs/{run_id}/generate` remains
   synchronous: it still returns the candidate list and writes artifacts.
   One workflow's unexpected fault becomes a `blocked` candidate so the rest of
   the estate can continue. That fault is not cached. Disk errors, database
   errors, and contract rejections, including an unsupported source, still fail
   the request. See [System Architecture](../Architecture/system-architecture.md#local-generation-runtime).

   In local and desktop modes (`ACCELERATOR_ALLOW_LOCAL_FILESYSTEM=true`), clicking **Generate Recommended Code** (or an item-type override) in the portal writes the compiled definitions, manifests, indexes, and deployment plan directly to `generated-fabric-workflows/` (or `ACCELERATOR_ARTIFACT_DIR`). In `server` mode (`ACCELERATOR_ALLOW_LOCAL_FILESYSTEM=false`), portal previews, dry runs, and ZIP downloads remain isolated in temporary directories and never mutate the server filesystem. CI dispatch writes to the shared directory by default. To leave it
   untouched, select **Isolate local deployment planning** or set
   `isolate_local_artifacts` to `true` in the deployment request. This uses
   temporary local files only; the remote CI repository must already contain the
   intended artifacts. It does not establish remote artifact provenance.
   Generation fails if two candidates for
   the same target would receive the same Fabric logical ID; this prevents publishing
   colliding definitions until a compatible identity migration is available. Current
   logical IDs also change when source content changes, so do not assume regenerated
   artifacts will update an existing Fabric item.

   To create and verify a separate run-scoped local publication, use:

   ```powershell
   tool publish <completed-run-id>
   tool verify-publication <completed-run-id> <publication-digest>
   ```

   The publication is stored under the local `.accelerator/publications` directory.
   Its manifest records file hashes; verification rejects modified or extra files.
   Treat it as read-only. To use it for dispatch, copy the exact publication into
   `published-fabric-workflows/<completed-run-id>/<publication-digest>` in the
   remote repository, and select that digest and the full expected commit SHA in
   the deployment form. The publication is not uploaded automatically. Follow
   your data-handling policies when placing artifacts in a repository.
   The local API also supports `POST /api/runs/{run_id}/publications`,
   `GET /api/runs/{run_id}/publications/{digest}`, and
   `GET /api/runs/{run_id}/publications/{digest}/download`. The download contains
   only manifest-listed files and is rejected if the publication has changed.

2. Inspect `generated-fabric-workflows/<platform>/<workflow>/`:
   * Deployable items include `*-create-item.json` envelopes, decoded definitions (`dataflow-mashup.pq`, `notebook-content.ipynb`, `pipeline-content.json`), `.platform` metadata, and `deployment-bundle.json`.
   * Unsupported or macro-dependent items emit `*-diagnostics.json` scaffolds only and are never given runnable create-item envelopes.
3. Run a pre-deployment dry run, then dispatch your allowlisted GitHub Actions or GitLab CI workflow (configured with Microsoft Entra OIDC federation per [Fabric CI/CD Setup](fabric-ci-cd-setup.md)) to publish to your Fabric `dev` workspace.
   You can optionally request a check against a full lowercase commit SHA. This
   check only runs when the selected ref contains the updated trusted CI
   definition and verification script; older GitLab definitions can ignore the
   request. With a publication digest, the local service compares regenerated
   artifacts to the publication and the updated CI definition checks the exact
   manifest and files. These checks depend on a trusted CI definition, checkout,
   and runner; dispatch alone is not proof of remote provenance. See
   [Fabric CI/CD Setup](fabric-ci-cd-setup.md#optional-publication-backed-dispatch).

## Workflow 3: Modular Python packages and stateless CLIs

Use the standalone libraries when embedding assessment or Fabric compilation into CI pipelines, notebooks, or custom automation without FastAPI or SQLite:

* `etl-migration-core`: Canonical `EtlPackage` IR, discovery, source adapters, and `TargetPlatformRegistry`
* `etl-portfolio-assessment`: Target-neutral portfolio assessment and `etl-assess` CLI
* `etl-target-fabric`: Microsoft Fabric evaluator, F-SKU capacity model, M/PySpark/Pipeline compilers, and `etl-fabric` CLI

```powershell
etl-assess preview .\alteryx-workflows
etl-assess assess .\alteryx-workflows
etl-assess evidence .\alteryx-workflows

etl-fabric evaluate .\alteryx-workflows\sample_alteryx_workflow.yxmd
etl-fabric compile .\alteryx-workflows\sample_alteryx_workflow.yxmd --target dataflow
```

The main CLI also offers `tool assess-neutral <path>` for a target-neutral
assessment using registered source plugins. It returns a nonzero exit code when no
supported workflows are found or parsing fails. The existing `tool assess` command
continues to return the Fabric-specific assessment.

To inspect registered target platforms and roadmap placeholder status from the main CLI or API:

```powershell
tool targets
tool plugins
```

`tool plugins` (and `GET /api/plugins`) also reports every installed plugin as `loaded`,
`failed`, or `skipped` with the reason, so a plugin that fails to load can
be diagnosed without reading logs. See [Troubleshooting](troubleshooting.md#plugins-faults-and-local-state).

See [Building Source and Target Plugins](building-plugins.md) to register custom source adapters or implement providers for Databricks, Azure Synapse, or Snowflake, and [PyPI Packages and Publishing Guide](pypi-packages.md) for installation, build, and release instructions.

## Understanding waves, targets, and diagnostics

### Migration wave assignment (Wave 1 to Wave 4)

| Complexity | Dataflow | Notebook or Pipeline | Combined Fabric solution | Manual redesign |
| :--- | :--- | :--- | :--- | :--- |
| Low | Wave 1 | Wave 2 | Wave 2 | Wave 4 |
| Medium | Wave 2 | Wave 2 | Wave 3 | Wave 4 |
| High | Wave 3 | Wave 3 | Wave 3 | Wave 4 |

Unsupported tools force at least Wave 2. Three or more unsupported component
types force Wave 4.

### Validation states

| State | Meaning | Deployable envelope emitted |
| :--- | :--- | :--- |
| `generated_unvalidated` | Compiler produced structurally valid Fabric definition; bindings and semantic parity still require review | Yes (`*-create-item.json`) |
| `scaffold` | One or more operations, macros, or graph shapes fall outside verified compiler coverage | No (`*-diagnostics.json` only) |
| `blocked` | Input validation, a dependency constraint, or an isolated unexpected generation fault prevents a deployable definition. Disk, database, and contract errors fail the request instead. | No (`*-diagnostics.json` only) |

## Security and operational guardrails

* Keep customer workflows, tenant GUIDs, credentials, and personal paths out of source control and issue trackers.
* Bind `tool serve` strictly to `127.0.0.1`; remote exposure is blocked by host and CSRF origin checks.
* A shared deployment must run in `server` mode with Entra ID sign-in. Each request then carries your identity and app role: **Reader** views runs and downloads results, **Operator** also uploads, starts, cancels, generates, publishes, and dispatches, and **Admin** also manages feature flags, organization pricing, and the audit log. You see only the runs you created; administrators see every run in the tenant, including runs from before the upgrade. Another user's run answers `404 Run not found`. See [Server identity and authorization](installation.md#server-identity-and-authorization).
* Replace all unresolved `source_paths`, connection bindings, and `transform_bindings` placeholders before promoting generated items beyond Development.
* Review [Troubleshooting](troubleshooting.md) if Power BI Direct Lake refreshes lag, notebook schemas need initialization, or workspace deployment encounters permission errors.
