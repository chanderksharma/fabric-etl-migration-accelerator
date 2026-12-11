---
title: Script Entry Points
description: Supported public scripts and internal deployment automation
---

## Public entry points

Use these five scripts for supported user workflows:

1. `Start-LocalApp.ps1` builds the six workspace wheels (including the optional
   `etl-pricing-org` commercial discount plugin) and starts the local browser
   application. Use `-VerifyOnly` for a bounded startup check.
2. `Build-DesktopApp.ps1` builds the portable Windows desktop package.
3. `Deploy-FabricWorkspace.ps1` deploys the Fabric Lakehouse, Environment,
   Notebooks, and ten Delta tables. The Fabric Direct Lake semantic model and
   both dedicated Power BI reports (`ETL Migration Assessment` and `Databricks
   Migration Assessment`) are optional.
4. `New-PowerBIDesktopProject.ps1` generates native DirectQuery PBIP projects
   with a local semantic model and both reports (`ETL Migration Assessment.pbip`
   and `Databricks Migration Assessment.pbip`).
5. `Deploy-FabricApp.ps1` deploys the Rayfin Fabric App independently from
   workspace provisioning.

The Fabric workspace command defaults to the data and Spark components:

```powershell
pwsh -NoProfile -File scripts\Deploy-FabricWorkspace.ps1 `
  -WorkspaceName "<workspace-name>" `
  -UseBrowserLogin
```

Add `-IncludeSemanticModel` to deploy the Direct Lake model. Add
`-IncludeFabricReport` with it to deploy both Fabric-hosted Power BI reports.

## Internal automation

These scripts remain supported for CI/CD and ALM automation, but they are not
general user entry points:

* `Deploy-FabricArtifacts.ps1`
* `Invoke-FabricAlm.ps1`
* `New-FabricDeploymentPipeline.ps1`
* `Assert-DeploymentPublication.ps1`
* `Assert-DeploymentRevision.ps1`

Other PowerShell and JavaScript files in this folder are shared modules,
payload builders, validation helpers, or bundle tooling used by the public and
internal entry points.
