---
title: PyPI Packages and Publishing Guide
description: Install, consume, build, validate, and publish etl-migration-core, etl-portfolio-assessment, etl-pricing-org, etl-source-databricks, etl-target-fabric, and fabric-etl-migration-accelerator packages
ms.date: 2026-12-08
ms.topic: how-to
---

## Package overview

The repository is organized as a multi-package Python monorepo producing six independent Python distributions with strict acyclic dependencies:

| PyPI package | Import module | Runtime dependencies | Primary use case |
| :--- | :--- | :--- | :--- |
| `etl-migration-core` | `etl_migration_core` | `pydantic`, `defusedxml` | Canonical `EtlPackage` IR, secure staging, built-in Azure Retail list pricing, source adapters, and target/pricing SPI |
| `etl-portfolio-assessment` | `etl_portfolio_assessment` | `etl-migration-core`, `defusedxml` | Target-neutral complexity, base effort, workload profiles, redacted evidence, `etl-assess` CLI |
| `etl-pricing-org` | `etl_pricing_org` | `etl-migration-core` | Optional organization commercial discount plugin (`etl_migration.pricing` entry point) layered over built-in Azure Retail list pricing when **Organization Pricing Discounts** is enabled |
| `etl-source-databricks` | `etl_source_databricks` | `etl-migration-core`, `defusedxml` | Pluggable Databricks Excel inventory parsing, invalid-row auto-exclusion, 1,239+ official Azure VM catalog, and observed-period Fabric Spark capacity sizing (v1.3.0) |
| `etl-target-fabric` | `etl_target_fabric` | `etl-migration-core`, `defusedxml` | Microsoft Fabric evaluator, F-SKU capacity model, M/PySpark/Pipeline compilers, artifact writer, dry-run planner, `etl-fabric` CLI |
| `fabric-etl-migration-accelerator` | `accelerator` | Core + assessment + Databricks + Fabric + `fastapi`, `jinja2`, `msal`, `uvicorn`, `typer`, `pyjwt` (plus optional `org-pricing` extra) | Local/server FastAPI + Jinja2 + HTMX workbench, SQLite WAL `RunService`, Feature Administration + editable pricing UI, Typer `tool` CLI, CI dispatchers, Desktop utility |

All packages require Python 3.12 or later (`requires-python = ">=3.12"`).

## Install packages

### From a configured PyPI or Azure Artifacts feed

Install only the capability layer your environment requires:

```bash
# Target-neutral portfolio assessment only (no FastAPI or Fabric deps)
pip install etl-portfolio-assessment

# Microsoft Fabric evaluator, capacity sizing, and compilers
pip install etl-target-fabric

# Portfolio assessment with Microsoft Fabric provider plugin included
pip install "etl-portfolio-assessment[fabric]"

# Full local analyst web UI, SQLite RunService, and CLI (Azure Retail list pricing)
pip install fabric-etl-migration-accelerator

# Full local analyst web UI with optional organization pricing discount plugin
pip install "fabric-etl-migration-accelerator[org-pricing]"
```

### From an internal Azure Artifacts feed

Configure `pip` with your organization's internal index URL:

```bash
pip install --index-url https://pkgs.dev.azure.com/<org>/<project>/_packaging/<feed>/pypi/simple/ etl-portfolio-assessment etl-target-fabric
```

### Run the local analyst app from built wheels

Launch the local web UI (`fabric-etl-migration-accelerator` with embedded Jinja2 + HTMX assets) or Windows desktop app strictly from the six built `.whl` files in `dist/` (no editable workspace source links):

```powershell
pwsh -NoProfile -File scripts\Start-LocalApp.ps1
```

For editable developer installs from the repository root, use `requirements-editable.txt` so all six workspace packages install together without adding non-portable `file://` URLs to `pyproject.toml`:

```powershell
python -m pip install -r requirements-editable.txt -e ".[dev]"
```

Pass `-VerifyOnly` to test wheel installation, non-editable metadata, and live `/health` + `/` + `/api/targets` endpoints cleanly. See [Installation and Runtime Modes](installation.md) for container (`Dockerfile`) and Windows desktop (`scripts\Build-DesktopApp.ps1`) wheel builds.

### From locally built wheels

Build all distributions from the repository root and install in an isolated environment:

```powershell
python -m pip wheel --no-deps --wheel-dir dist ./packages/etl-migration-core ./packages/etl-portfolio-assessment ./packages/etl-pricing-org ./packages/etl-source-databricks ./packages/etl-target-fabric .
python -m venv .venv-assess
.\.venv-assess\Scripts\python.exe -m pip install --find-links dist etl-migration-core etl-portfolio-assessment
.\.venv-assess\Scripts\etl-assess.exe assess .\alteryx-workflows
```

## Python SDK quickstart

### Target-neutral portfolio assessment

```python
from pathlib import Path
from etl_portfolio_assessment.service.application import PortfolioAssessmentApplication

app = PortfolioAssessmentApplication()
result = app.assess_neutral(Path("alteryx-workflows"))
print(result.workflow_count, result.failed_count)
```

### Microsoft Fabric evaluation and compilation

```python
from pathlib import Path
from etl_migration_core.sources.defaults import create_default_registry
from etl_migration_core.targets import create_target_registry
from etl_target_fabric.compilers.alteryx import generate_candidate

targets = create_target_registry()
fabric = targets.require_implemented("fabric", capability="codegen")

sources = create_default_registry()
workflow = Path("alteryx-workflows/sample_alteryx_workflow.yxmd")
detected = sources.detect(workflow, workflow.name)
package = sources.parse(workflow, detected.match)

evaluation = fabric.evaluator().evaluate_asset(
    package,
    package.assets[0],
    base_reason="Static analysis",
)
candidate = generate_candidate(workflow, "dataflow")
print(evaluation.recommended_target, candidate.validation_state)
```

## Build and validate packages locally

Run the full quality, build, metadata, and isolated-wheel verification sequence before publishing:

```powershell
ruff check src packages tests examples
mypy
pytest --cov-fail-under=80
python -m pip wheel --no-deps --wheel-dir dist ./packages/etl-migration-core ./packages/etl-portfolio-assessment ./packages/etl-source-databricks ./packages/etl-target-fabric .
python -m pip install twine
twine check dist/*.whl
```

Verify each library wheel runs cleanly without `fastapi` or sibling packages when optional:

```powershell
python -m venv $env:TEMP\wheel-assess-venv
& "$env:TEMP\wheel-assess-venv\Scripts\python.exe" -m pip install --find-links dist etl-migration-core etl-portfolio-assessment
& "$env:TEMP\wheel-assess-venv\Scripts\python.exe" -c "import sys; from pathlib import Path; from etl_portfolio_assessment.service.application import PortfolioAssessmentApplication; res = PortfolioAssessmentApplication().assess_neutral(Path('alteryx-workflows')); assert res.workflow_count > 0 and 'fastapi' not in sys.modules"

python -m venv $env:TEMP\wheel-fabric-venv
& "$env:TEMP\wheel-fabric-venv\Scripts\python.exe" -m pip install --find-links dist etl-migration-core etl-target-fabric
& "$env:TEMP\wheel-fabric-venv\Scripts\python.exe" -c "import sys; from etl_migration_core.targets import create_target_registry; reg = create_target_registry(); assert reg.require_implemented('fabric', capability='codegen').platform_id == 'fabric'; assert 'fastapi' not in sys.modules"
```

## Publish packages

### Governance and license prerequisite

> [!CAUTION]
> Internal InnerSource licensing restricts distribution to Microsoft internal use and InnerSource reuse. Publish to an internal Azure Artifacts PyPI feed while internal, or obtain Microsoft Legal and Open Source Programs Office (OSPO) approval and apply an OSI-approved license before publishing to public PyPI.

### Option A: Publish to an internal Azure Artifacts PyPI feed

1. Create or reuse a Python feed in Azure Artifacts inside your Microsoft organization.
2. Authenticate using `artifacts-keyring` or a scoped feed token and upload the checked distributions:

   ```powershell
   twine upload --repository-url https://pkgs.dev.azure.com/<org>/<project>/_packaging/<feed>/pypi/upload/ dist/*.whl
   ```

### Option B: Automated GitHub Actions release to PyPI (OIDC Trusted Publishing)

The optional GitHub Actions release workflow `.github/workflows/publish-packages.yml` builds all four packages, verifies `twine check` and isolated wheel smoke tests, and publishes using OpenID Connect (OIDC) Trusted Publishing without storing long-lived PyPI API tokens.

1. Reserve the package names (`etl-migration-core`, `etl-portfolio-assessment`, `etl-target-fabric`, `fabric-etl-migration-accelerator`) on PyPI or TestPyPI and configure a Trusted Publisher for your GitHub repository, workflow `publish-packages.yml`, and environment `pypi`.
2. In your GitHub repository settings, create the protected `pypi` environment (add required reviewers) and set repository variable `PYPI_PUBLISH_ENABLED` to `true`.
3. Bump matching `version` fields across the root `pyproject.toml`, `src/accelerator/__init__.py`, and `packages/*/pyproject.toml` + `__init__.py` files, then push a release tag matching `v*` (for example `v1.0.0`).
4. Approve the `pypi` environment deployment when prompted in GitHub Actions.

## Related documentation

* [User Guide](user-guide.md) for end-to-end FEMA, UI, and CLI workflows
* [Building Source and Target Plugins](building-plugins.md) for extending `etl_migration.sources` and `etl_migration.targets`
* [Pluggable Architecture Implementation Plan](../Planning/pluggable-architecture-implementation-plan.md) for package boundaries and separation of duties
