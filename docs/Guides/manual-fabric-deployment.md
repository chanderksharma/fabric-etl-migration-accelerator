---
title: Fabric Semantic Model and Report Deployment
description: Deploy optional Fabric BI artifacts or generate native Power BI Desktop projects
ms.date: 2026-12-08
ms.topic: how-to
---

## Fabric Semantic Model and Report Deployment

The accelerator supports two Power BI paths:

* Optional Fabric-hosted Direct Lake semantic model and two dedicated reports (`ETL Migration Assessment` for Alteryx and Informatica, and `Databricks Migration Assessment` for Databricks)
* Native Power BI Desktop projects with a shared local DirectQuery semantic model

Fabric workspace deployment no longer requires either BI artifact.

## Prerequisites

Install or configure:

* PowerShell 7
* Node.js 20 or later
* Azure CLI
* Contributor, Member, or Admin access to the target Fabric workspace
* An existing assessment Lakehouse with the initialized `etl_*` Delta tables
* Power BI Desktop for the DirectQuery path
* `powerbi-report-author` 0.3.0 or later when PBIR validation is required

## Deploy Fabric-hosted BI artifacts

Validate the optional semantic model and report payloads without changing
Fabric:

```powershell
pwsh -NoProfile -File scripts\Deploy-FabricWorkspace.ps1 `
  -WorkspaceName "<workspace-name>" `
  -IncludeSemanticModel `
  -IncludeFabricReport `
  -DryRun
```

Deploy or update the workspace and optional BI artifacts:

```powershell
pwsh -NoProfile -File scripts\Deploy-FabricWorkspace.ps1 `
  -WorkspaceName "<workspace-name>" `
  -IncludeSemanticModel `
  -IncludeFabricReport `
  -UseBrowserLogin
```

Use `-UseAzCli` instead of `-UseBrowserLogin` to reuse an existing Azure CLI
session. Do not combine the two switches. Use `-IncludeSemanticModel` without
`-IncludeFabricReport` when only the Direct Lake model is required.

The report option requires the semantic-model option. The installer resolves
the Lakehouse IDs, creates or updates the model and report definitions, and
writes their item IDs to the deployment summary.

### Deploy from a Fabric notebook

`notebooks/Deploy_FEMA.ipynb` performs the same installation from inside the
target workspace. Build the bundle with `node scripts/build-fema-bundle.mjs`,
upload the whole `fema-deployment-bundle` folder to the notebook's default
Lakehouse `Files` area, and set `CONFIRM_DEPLOY = True`. The notebook loads its
Fabric REST client from the bundle's `scripts/fabric_rest.py`, so stage the
complete bundle rather than individual files. That client follows the same
retry, polling, and token rules as the PowerShell scripts; see the
[Fabric REST client contract](../Architecture/fabric-rest-client-contract.md).

## Generate a Power BI Desktop DirectQuery project

Generate a native local semantic model and report:

```powershell
pwsh -NoProfile -File scripts\New-PowerBIDesktopProject.ps1 `
  -SqlEndpoint "<server>.datawarehouse.fabric.microsoft.com" `
  -DatabaseName "ETL_Migration_Assessment_Lakehouse"
```

The script writes the projects under `dist\directquery-desktop`:

* `ETL Migration Assessment.pbip`
* `Databricks Migration Assessment.pbip`
* `ETL Migration Assessment Model.SemanticModel`
* `ETL Migration Assessment.Report`
* `Databricks Migration Assessment.Report`

The semantic model uses `Sql.Database` DirectQuery partitions. Both reports use
local `byPath` references to the sibling semantic model.

Open either `.pbip` file in Power BI Desktop, authenticate to the Fabric SQL
analytics endpoint with your organizational account, review the model and
report, and publish when ready.

Pass `-Force` to replace an existing generated project. The generator runs
`powerbi-report-author validate` when that command is available. Pass
`-RequireValidation` to fail when the validator is missing.

## Deploy the Fabric App

The Fabric App is independent from workspace and Power BI Desktop setup. It
currently requires an existing Fabric semantic model:

```powershell
pwsh -NoProfile -File scripts\Deploy-FabricApp.ps1 `
  -WorkspaceName "<workspace-name>" `
  -UseBrowserLogin
```

Sign in to Rayfin before a live app deployment. Use `-DryRun` to validate the
local app, workspace identifiers, and deployment inputs without changing
Fabric.
