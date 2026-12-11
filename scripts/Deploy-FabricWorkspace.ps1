#!/usr/bin/env pwsh
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#Requires -Version 7.0

<#
.SYNOPSIS
    Deploys the full Microsoft Fabric ETL Migration Accelerator stack into a Fabric workspace.
.DESCRIPTION
    Opens browser sign-in by default when service-principal client or tenant IDs
    are absent. Use UseAzCli to reuse the current Azure CLI session.
    Implements a FEMA-style, idempotent workspace installation in dependency order:
      1. Resolve (or optionally create) the target Fabric workspace
      2. Create or reuse the target workspace Folder (default: FEMA)
      3. Create or reuse the assessment Lakehouse inside the folder
      4. Build/locate the Python wheel and publish a Fabric Runtime 2.0 Environment inside the folder
      5. Create or update the Assessment Notebook inside the folder bound to the Lakehouse and Environment
      6. Bootstrap the eight empty etl_* Delta tables (idempotent schema-on-first-deploy)
      7. Optionally create or update the Fabric Direct Lake Semantic Model
      8. Optionally create or update the Fabric Power BI Report
.PARAMETER WorkspaceName
    Target Fabric workspace display name.
.PARAMETER WorkspaceId
    Target Fabric workspace GUID. Defaults to FABRIC_WORKSPACE_ID when WorkspaceName is omitted.
.PARAMETER CreateWorkspace
    Creates WorkspaceName on CapacityId if it does not already exist.
.PARAMETER CapacityId
    Fabric capacity GUID used when CreateWorkspace is set.
.PARAMETER FolderName
    Workspace folder display name (or '/'-separated folder path) that holds all deployed items.
    Pass an empty string to deploy directly at the workspace root.
.PARAMETER LakehouseName
    Display name for the assessment Lakehouse.
.PARAMETER EnvironmentName
    Display name for the Fabric Runtime 2.0 Environment.
.PARAMETER NotebookName
    Display name for the assessment Notebook.
.PARAMETER SemanticModelName
    Display name for the Direct Lake Semantic Model.
.PARAMETER ReportName
    Display name for the Alteryx & Informatica Power BI Report.
.PARAMETER DatabricksReportName
    Display name for the dedicated Databricks Power BI Report.
.PARAMETER IncludeSemanticModel
    Deploys the optional Fabric Direct Lake semantic model.
.PARAMETER IncludeFabricReport
    Deploys the optional Fabric report. Requires IncludeSemanticModel.
.PARAMETER WheelPath
    Optional pre-built accelerator wheel (.whl) or directory containing the three package wheels.
    When omitted, reuses a complete wheel set in dist/ and builds only when wheels are missing.
.PARAMETER EnvironmentYmlPath
    Path to the pip external-libraries YAML file for the Fabric Environment.
.PARAMETER SkipWheelBuild
    Skips `python -m pip wheel` and uses WheelPath or the newest wheel under dist/.
.PARAMETER RebuildWheels
    Rebuilds the workspace wheels in dist/ even when a complete cached set exists.
    Cannot be combined with SkipWheelBuild or WheelPath. DryRun never builds wheels.
.PARAMETER SkipEnvironmentPublish
    Skips uploading libraries to and publishing the Fabric Environment.
.PARAMETER SkipSchemaBootstrap
    Skips running the notebook with INITIALIZE_SCHEMA_ONLY=true after deployment.
.PARAMETER UseAzCli
    Acquires the Fabric token directly via `az account get-access-token`.
.PARAMETER UseBrowserLogin
    Opens the Azure CLI browser sign-in before acquiring user tokens.
.PARAMETER TenantId
    Optional Microsoft Entra tenant for UseBrowserLogin. Defaults to AZURE_TENANT_ID.
.PARAMETER OutputSummaryPath
    Optional path to write a nonsecret JSON summary of deployed Fabric item IDs.
.PARAMETER DryRun
    Validates local assets, builds all definition payloads in a temporary directory,
    checks for unresolved tokens, and prints the deployment plan without calling Fabric.
.EXAMPLE
    ./scripts/Deploy-FabricWorkspace.ps1 -WorkspaceName 'ETL Migration Dev' -DryRun
.EXAMPLE
    ./scripts/Deploy-FabricWorkspace.ps1 -WorkspaceName 'ETL Migration Dev' -UseAzCli
.EXAMPLE
    ./scripts/Deploy-FabricWorkspace.ps1 -WorkspaceName 'ETL Migration Dev' -UseBrowserLogin
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$WorkspaceName,

    [Parameter(Mandatory = $false)]
    [string]$WorkspaceId,

    [Parameter(Mandatory = $false)]
    [switch]$CreateWorkspace,

    [Parameter(Mandatory = $false)]
    [string]$CapacityId,

    [Parameter(Mandatory = $false)]
    [string]$FolderName = 'FEMA',

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$LakehouseName = 'ETL_Migration_Assessment_Lakehouse',

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$EnvironmentName = 'ETL_Migration_Assessment_Env',

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$NotebookName = 'ETL Migration Assessment',

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$SemanticModelName = 'ETL Migration Assessment Model',

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$ReportName = 'ETL Migration Assessment',

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$DatabricksReportName = 'Databricks Migration Assessment',

    [Parameter(Mandatory = $false)]
    [switch]$IncludeSemanticModel,

    [Parameter(Mandatory = $false)]
    [switch]$IncludeFabricReport,

    [Parameter(Mandatory = $false)]
    [string]$WheelPath,

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$EnvironmentYmlPath = (Join-Path $PSScriptRoot 'fabric-environment.yml'),

    [Parameter(Mandatory = $false)]
    [switch]$SkipWheelBuild,

    [Parameter(Mandatory = $false)]
    [switch]$RebuildWheels,

    [Parameter(Mandatory = $false)]
    [switch]$SkipEnvironmentPublish,

    [Parameter(Mandatory = $false)]
    [switch]$SkipSchemaBootstrap,

    [Parameter(Mandatory = $false)]
    [switch]$UseAzCli,

    [Parameter(Mandatory = $false)]
    [switch]$UseBrowserLogin,

    [Parameter(Mandatory = $false)]
    [string]$TenantId = $env:AZURE_TENANT_ID,

    [Parameter(Mandatory = $false)]
    [string]$OutputSummaryPath,

    [Parameter(Mandatory = $false)]
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$FabricApi = 'https://api.fabric.microsoft.com/v1'
$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$GuidPattern = '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$'

Import-Module (Join-Path $PSScriptRoot 'FabricDeployment.psm1') -Force
Import-Module (Join-Path $PSScriptRoot 'FabricApi.psm1') -Force

if ($IncludeFabricReport -and -not $IncludeSemanticModel) {
    throw '-IncludeFabricReport requires -IncludeSemanticModel.'
}

if ($UseAzCli -and $UseBrowserLogin) {
    throw 'Use either -UseAzCli or -UseBrowserLogin, not both.'
}

function Resolve-TargetWorkspace {
    [CmdletBinding()]
    param(
        [string]$Name,
        [string]$Id,
        [switch]$Create,
        [string]$Capacity,
        [string]$Token
    )

    if (-not [string]::IsNullOrWhiteSpace($Name) -and -not [string]::IsNullOrWhiteSpace($Id)) {
        throw 'Provide either -WorkspaceName or -WorkspaceId, not both.'
    }
    if ([string]::IsNullOrWhiteSpace($Name) -and [string]::IsNullOrWhiteSpace($Id)) {
        $Id = $env:FABRIC_WORKSPACE_ID
    }
    if (-not [string]::IsNullOrWhiteSpace($Id)) {
        if ($Id -notmatch $GuidPattern) {
            throw "WorkspaceId must be a valid GUID: $Id"
        }
        $Ws = Invoke-FabricRequest -Method Get -Uri "$FabricApi/workspaces/$Id" `
            -Token $Token -SkillName 'onelake-catalog-cli'
        return [pscustomobject]@{
            id          = [string]$Ws.id
            displayName = [string]$Ws.displayName
        }
    }

    if ([string]::IsNullOrWhiteSpace($Name)) {
        throw 'Provide -WorkspaceName or -WorkspaceId (or set FABRIC_WORKSPACE_ID).'
    }

    $Workspaces = @(Get-FabricCollection -Uri "$FabricApi/workspaces" -Token $Token -SkillName 'onelake-catalog-cli')
    $Match = @($Workspaces | Where-Object { $_.displayName -ceq $Name })
    if ($Match.Count -gt 1) {
        throw "Multiple workspaces matched exact displayName '$Name'."
    }
    if ($Match.Count -eq 1) {
        return [pscustomobject]@{
            id          = [string]$Match[0].id
            displayName = [string]$Match[0].displayName
        }
    }

    if (-not $Create) {
        throw "Workspace '$Name' was not found. Pass -CreateWorkspace with -CapacityId to create it."
    }
    if ([string]::IsNullOrWhiteSpace($Capacity) -or $Capacity -notmatch $GuidPattern) {
        throw 'Provide a valid -CapacityId GUID when creating a new workspace.'
    }

    $CreateBody = @{
        displayName = $Name
        capacityId  = $Capacity
        description = 'Microsoft Fabric ETL Migration Accelerator workspace'
    } | ConvertTo-Json -Compress
    $Created = Invoke-FabricRequest -Method Post -Uri "$FabricApi/workspaces" `
        -Token $Token -SkillName 'onelake-catalog-cli' -Body $CreateBody
    return [pscustomobject]@{
        id          = [string]$Created.id
        displayName = [string]$Created.displayName
    }
}

function Resolve-OrCreateSimpleItem {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$WorkspaceGuid,

        [Parameter(Mandatory = $true)]
        [string]$Collection,

        [Parameter(Mandatory = $true)]
        [string]$DisplayName,

        [Parameter(Mandatory = $true)]
        [string]$Description,

        [string]$FolderId,

        [Parameter(Mandatory = $true)]
        [string]$SkillName,

        [Parameter(Mandatory = $true)]
        [string]$Token
    )

    $Items = @(Get-FabricCollection -Uri "$FabricApi/workspaces/$WorkspaceGuid/$Collection" -Token $Token -SkillName $SkillName)
    $Existing = @($Items | Where-Object { $_.displayName -ceq $DisplayName })
    if ($Existing.Count -gt 1) {
        throw "Multiple $Collection items matched exact displayName '$DisplayName'."
    }
    if ($Existing.Count -eq 1) {
        $ItemId = [string]$Existing[0].id
        Move-FabricItemToFolder -WorkspaceId $WorkspaceGuid -ItemId $ItemId `
            -CurrentFolderId ([string]$Existing[0].folderId) -TargetFolderId $FolderId `
            -Token $Token -SkillName 'onelake-catalog-cli'
        return [pscustomobject]@{
            id          = $ItemId
            displayName = [string]$Existing[0].displayName
            action      = 'reused'
        }
    }

    $BodyHash = @{
        displayName = $DisplayName
        description = $Description
    }
    if (-not [string]::IsNullOrWhiteSpace($FolderId)) {
        $BodyHash['folderId'] = $FolderId
    }
    $Body = $BodyHash | ConvertTo-Json -Compress
    $Created = Invoke-FabricRequest -Method Post `
        -Uri "$FabricApi/workspaces/$WorkspaceGuid/$Collection" `
        -Token $Token -SkillName $SkillName -Body $Body
    if (-not [string]::IsNullOrWhiteSpace([string]$Created.id)) {
        return [pscustomobject]@{
            id          = [string]$Created.id
            displayName = [string]$Created.displayName
            action      = 'created'
        }
    }
    $Refetched = @(
        Get-FabricCollection -Uri "$FabricApi/workspaces/$WorkspaceGuid/$Collection" `
            -Token $Token -SkillName $SkillName |
            Where-Object { $_.displayName -ceq $DisplayName }
    )
    if ($Refetched.Count -ne 1) {
        throw "Created $Collection item '$DisplayName' could not be resolved by displayName."
    }
    return [pscustomobject]@{
        id          = [string]$Refetched[0].id
        displayName = [string]$Refetched[0].displayName
        action      = 'created'
    }
}

function Wait-EnvironmentIdle {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$WorkspaceGuid,

        [Parameter(Mandatory = $true)]
        [string]$EnvironmentId,

        [Parameter(Mandatory = $true)]
        [string]$Token
    )

    for ($Attempt = 0; $Attempt -lt 120; $Attempt++) {
        $EnvItem = Invoke-FabricRequest -Method Get `
            -Uri "$FabricApi/workspaces/$WorkspaceGuid/environments/$EnvironmentId" `
            -Token $Token -SkillName 'spark-cli'
        $State = [string]$EnvItem.properties.publishDetails.state
        if ($State -notin @('Running', 'Waiting')) {
            return $State
        }
        Start-Sleep -Seconds 5
    }
    throw "Timed out waiting for environment $EnvironmentId publish state."
}

function Resolve-WheelArtifacts {
    [CmdletBinding()]
    param(
        [string]$ExplicitPath,
        [switch]$SkipBuild,
        [switch]$Rebuild,
        [switch]$IsDryRun
    )

    if ($Rebuild -and ($SkipBuild -or -not [string]::IsNullOrWhiteSpace($ExplicitPath))) {
        throw '-RebuildWheels cannot be combined with -SkipWheelBuild or -WheelPath.'
    }

    $WheelPatterns = @(
        'etl_migration_core-*.whl',
        'etl_portfolio_assessment-*.whl',
        'etl_source_databricks-*.whl',
        'etl_target_fabric-*.whl'
    )
    $BuiltWheels = $false

    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (Test-Path -LiteralPath $ExplicitPath -PathType Leaf) {
            return @((Resolve-Path -LiteralPath $ExplicitPath).Path)
        }
        if (Test-Path -LiteralPath $ExplicitPath -PathType Container) {
            $SearchDir = (Resolve-Path -LiteralPath $ExplicitPath).Path
        }
        else {
            throw "WheelPath not found: $ExplicitPath"
        }
    }
    else {
        $SearchDir = Join-Path $RepoRoot 'dist'
        $HasCompleteWheelCache = Test-Path -LiteralPath $SearchDir -PathType Container
        if ($HasCompleteWheelCache) {
            foreach ($Pattern in $WheelPatterns) {
                if (-not (Get-ChildItem -LiteralPath $SearchDir -Filter $Pattern -File |
                    Select-Object -First 1)) {
                    $HasCompleteWheelCache = $false
                    break
                }
            }
        }
        if (-not $SkipBuild -and -not $IsDryRun -and ($Rebuild -or -not $HasCompleteWheelCache)) {
            if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
                throw 'python (with pip) is required to build the Python wheels (or pass -WheelPath / -SkipWheelBuild).'
            }
            New-Item -ItemType Directory -Path $SearchDir -Force | Out-Null
            Write-Host "Building workspace wheels in $SearchDir..."
            Push-Location $RepoRoot
            try {
                & python -m pip wheel --no-deps --wheel-dir $SearchDir `
                    ./packages/etl-migration-core `
                    ./packages/etl-portfolio-assessment `
                    ./packages/etl-source-databricks `
                    ./packages/etl-target-fabric `
                    . | Out-Host
                if ($LASTEXITCODE -ne 0) {
                    throw 'python -m pip wheel failed.'
                }
                $BuiltWheels = $true
            }
            finally {
                Pop-Location
            }
        }
    }

    if (Test-Path -LiteralPath $SearchDir -PathType Container) {
        $Selected = [System.Collections.Generic.List[string]]::new()
        $Missing = [System.Collections.Generic.List[string]]::new()
        foreach ($Pattern in $WheelPatterns) {
            $Latest = Get-ChildItem -LiteralPath $SearchDir -Filter $Pattern -File |
                Sort-Object LastWriteTimeUtc -Descending |
                Select-Object -First 1
            if ($Latest) {
                $Selected.Add($Latest.FullName)
            }
            else {
                $Missing.Add($Pattern)
            }
        }
        if ($Selected.Count -eq $WheelPatterns.Count) {
            if (-not $BuiltWheels -and [string]::IsNullOrWhiteSpace($ExplicitPath)) {
                Write-Host "Reusing cached workspace wheels from $SearchDir. Use -RebuildWheels after package source changes."
            }
            return $Selected.ToArray()
        }
        if (-not $IsDryRun -and $Selected.Count -gt 0) {
            throw "Incomplete workspace wheels in $SearchDir; missing: $($Missing -join ', ')"
        }
    }

    if ($IsDryRun) {
        return @('<built via python -m pip wheel>')
    }
    throw "No workspace wheels found in $SearchDir. Run 'python -m pip wheel --no-deps --wheel-dir dist ./packages/etl-migration-core ./packages/etl-portfolio-assessment ./packages/etl-source-databricks ./packages/etl-target-fabric .' or pass -WheelPath."
}

$OrderFile = Join-Path $PSScriptRoot 'deployment_order.json'
if (-not (Test-Path -LiteralPath $OrderFile -PathType Leaf)) {
    throw "Missing deployment manifest: $OrderFile"
}
$null = Get-Content -LiteralPath $OrderFile -Raw | ConvertFrom-Json

$NotebookSource = Join-Path $RepoRoot 'notebooks/fabric-portfolio-assessment.ipynb'
$SourceNotebookDefinitions = @(
    @{
        family      = 'alteryx'
        displayName = 'ETL Migration Assessment - Alteryx'
        source      = (Join-Path $RepoRoot 'notebooks/fabric-alteryx-assessment.ipynb')
    }
    @{
        family      = 'informatica'
        displayName = 'ETL Migration Assessment - Informatica'
        source      = (Join-Path $RepoRoot 'notebooks/fabric-informatica-assessment.ipynb')
    }
    @{
        family      = 'databricks'
        displayName = 'ETL Migration Assessment - Databricks'
        source      = (Join-Path $RepoRoot 'notebooks/fabric-databricks-assessment.ipynb')
    }
)
$SemanticModelBuilder = Join-Path $PSScriptRoot 'build-powerbi-semantic-model-payload.mjs'
$ReportBuilder = Join-Path $PSScriptRoot 'build-powerbi-report-payload.mjs'
$NotebookBuilder = Join-Path $PSScriptRoot 'build-notebook-payload.mjs'

$RequiredPaths = @($NotebookSource, $NotebookBuilder) +
    @($SourceNotebookDefinitions | ForEach-Object { $_.source })
if ($IncludeSemanticModel) {
    $RequiredPaths += $SemanticModelBuilder
}
if ($IncludeFabricReport) {
    $RequiredPaths += $ReportBuilder
}
foreach ($RequiredPath in $RequiredPaths) {
    if (-not (Test-Path -LiteralPath $RequiredPath -PathType Leaf)) {
        throw "Required deployment asset missing: $RequiredPath"
    }
}
if (-not $SkipEnvironmentPublish -and -not (Test-Path -LiteralPath $EnvironmentYmlPath -PathType Leaf)) {
    throw "Environment YAML file missing: $EnvironmentYmlPath"
}

$ResolvedWheels = @(Resolve-WheelArtifacts -ExplicitPath $WheelPath -SkipBuild:$SkipWheelBuild `
    -Rebuild:$RebuildWheels -IsDryRun:$DryRun)
$ResolvedWheel = $ResolvedWheels[-1]

$TempDir = Join-Path ([IO.Path]::GetTempPath()) ("fabric-etl-deploy-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $TempDir -Force | Out-Null

try {
    if ($DryRun) {
        $SyntheticWsId = if ($WorkspaceId -match $GuidPattern) { $WorkspaceId } else { '11111111-1111-4111-8111-111111111111' }
        $SyntheticLhId = '22222222-2222-4222-8222-222222222222'
        $SyntheticEnvId = '33333333-3333-4333-8333-333333333333'
        $SyntheticSmId = '44444444-4444-4444-8444-444444444444'

        $NbPayloadPath = Join-Path $TempDir 'notebook-payload.json'
        & node $NotebookBuilder --workspace-id $SyntheticWsId --lakehouse-id $SyntheticLhId `
            --lakehouse-name $LakehouseName --environment-id $SyntheticEnvId `
            --display-name $NotebookName --out $NbPayloadPath --force
        if ($LASTEXITCODE -ne 0) { throw 'Notebook payload validation failed.' }
        foreach ($Definition in $SourceNotebookDefinitions) {
            $WrapperPayloadPath = Join-Path $TempDir (
                "notebook-$($Definition.family)-payload.json"
            )
            & node $NotebookBuilder --source $Definition.source `
                --workspace-id $SyntheticWsId --lakehouse-id $SyntheticLhId `
                --lakehouse-name $LakehouseName `
                --environment-id $SyntheticEnvId `
                --display-name $Definition.displayName `
                --out $WrapperPayloadPath --force
            if ($LASTEXITCODE -ne 0) {
                throw "Notebook payload validation failed for $($Definition.family)."
            }
        }

        if ($IncludeSemanticModel) {
            $SmPayloadPath = Join-Path $TempDir 'semantic-model-payload.json'
            & node $SemanticModelBuilder --workspace-id $SyntheticWsId `
                --lakehouse-id $SyntheticLhId --out $SmPayloadPath
            if ($LASTEXITCODE -ne 0) {
                throw 'Semantic model payload validation failed.'
            }
        }
        if ($IncludeFabricReport) {
            $RptPayloadPath = Join-Path $TempDir 'report-payload.json'
            & node $ReportBuilder --semantic-model-id $SyntheticSmId `
                --display-name $ReportName --out $RptPayloadPath --force
            if ($LASTEXITCODE -ne 0) {
                throw 'Report payload validation failed.'
            }
            $DbxRptSourceDir = Join-Path $RepoRoot 'powerbi\Databricks Migration Assessment.Report'
            $DbxRptPayloadPath = Join-Path $TempDir 'databricks-report-payload.json'
            & node $ReportBuilder --semantic-model-id $SyntheticSmId `
                --source-dir $DbxRptSourceDir `
                --display-name $DatabricksReportName --out $DbxRptPayloadPath --force
            if ($LASTEXITCODE -ne 0) {
                throw 'Databricks report payload validation failed.'
            }
        }

        $Summary = [ordered]@{
            mode                  = 'dry-run'
            workspace             = if ($WorkspaceName) { $WorkspaceName } else { $SyntheticWsId }
            folderName            = $FolderName
            lakehouseName         = $LakehouseName
            environmentName       = $EnvironmentName
            wheel                 = $ResolvedWheel
            notebookName          = $NotebookName
            sourceNotebookNames   = @(
                $SourceNotebookDefinitions | ForEach-Object { $_.displayName }
            )
            schemaBootstrap       = (-not $SkipSchemaBootstrap)
            includeSemanticModel  = [bool]$IncludeSemanticModel
            semanticModelName     = if ($IncludeSemanticModel) { $SemanticModelName } else { $null }
            includeFabricReport   = [bool]$IncludeFabricReport
            reportName            = if ($IncludeFabricReport) { $ReportName } else { $null }
            databricksReportName  = if ($IncludeFabricReport) { $DatabricksReportName } else { $null }
            payloadPartsValidated = $true
        }
        if (-not [string]::IsNullOrWhiteSpace($OutputSummaryPath)) {
            $Summary | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $OutputSummaryPath -Encoding utf8
        }
        Write-Host ($Summary | ConvertTo-Json -Depth 10)
        return
    }

    $Token = Get-FabricAccessToken -AllowAzCliFallback -UseAzCli:$UseAzCli `
        -UseBrowserLogin:$UseBrowserLogin -TenantId $TenantId
    $Workspace = Resolve-TargetWorkspace -Name $WorkspaceName -Id $WorkspaceId `
        -Create:$CreateWorkspace -Capacity $CapacityId -Token $Token
    $WsId = $Workspace.id
    Write-Host "Target workspace: $($Workspace.displayName) ($WsId)"

    # 0. Folder (optional, defaults to 'FEMA')
    $Folder = if (-not [string]::IsNullOrWhiteSpace($FolderName)) {
        Resolve-OrCreateFabricFolderPath -WorkspaceId $WsId -FolderPath $FolderName `
            -Token $Token -SkillName 'onelake-catalog-cli'
    }
    else {
        $null
    }
    $FolderId = if ($Folder) { $Folder.id } else { $null }
    if ($Folder) {
        Write-Host "Folder ($($Folder.action)): $($Folder.displayName) ($FolderId)"
    }

    # 1. Lakehouse
    $Lakehouse = Resolve-OrCreateSimpleItem -WorkspaceGuid $WsId -Collection 'lakehouses' `
        -DisplayName $LakehouseName `
        -Description 'Governed Lakehouse storing staged ETL intake files and normalized assessment Delta tables.' `
        -FolderId $FolderId -SkillName 'onelake-catalog-cli' -Token $Token
    Write-Host "Lakehouse ($($Lakehouse.action)): $($Lakehouse.displayName) ($($Lakehouse.id))"

    # 2. Environment + Runtime 2.0 + Wheel + External Libraries + Publish
    $Environment = Resolve-OrCreateSimpleItem -WorkspaceGuid $WsId -Collection 'environments' `
        -DisplayName $EnvironmentName `
        -Description 'Fabric Runtime 2.0 (Python 3.13) environment with ETL Migration Accelerator wheel.' `
        -FolderId $FolderId -SkillName 'spark-cli' -Token $Token
    Write-Host "Environment ($($Environment.action)): $($Environment.displayName) ($($Environment.id))"

    if (-not $SkipEnvironmentPublish) {
        $null = Wait-EnvironmentIdle -WorkspaceGuid $WsId -EnvironmentId $Environment.id -Token $Token

        $SparkComputeBody = @{ runtimeVersion = '2.0' } | ConvertTo-Json -Compress
        $null = Invoke-FabricRequest -Method Patch `
            -Uri "$FabricApi/workspaces/$WsId/environments/$($Environment.id)/staging/sparkcompute?beta=false" `
            -Token $Token -SkillName 'spark-cli' -Body $SparkComputeBody

        try {
            $StagedLibs = Invoke-FabricRequest -Method Get `
                -Uri "$FabricApi/workspaces/$WsId/environments/$($Environment.id)/staging/libraries" `
                -Token $Token -SkillName 'spark-cli'
        }
        catch {
            if ($_.Exception.Message -notmatch '"errorCode":"EnvironmentLibrariesNotFound"') {
                throw
            }
            $StagedLibs = [pscustomobject]@{
                customLibraries = [pscustomobject]@{ wheelFiles = @() }
            }
            Write-Host 'Environment has no staged libraries yet; uploading the requested libraries.'
        }
        $DesiredWheelNames = @($ResolvedWheels | ForEach-Object { [IO.Path]::GetFileName($_) })
        foreach ($ExistingWheel in @($StagedLibs.customLibraries.wheelFiles)) {
            $NameStr = [string]$ExistingWheel
            if ([string]::IsNullOrWhiteSpace($NameStr)) { continue }
            $IsLegacyMonolith = $NameStr -like 'fabric_etl_migration_accelerator-*.whl'
            $IsSupersededWorkspaceWheel = (
                $NameStr -match '^(etl_migration_core|etl_portfolio_assessment|etl_source_databricks|etl_target_fabric)-.*\.whl$' -and
                $NameStr -notin $DesiredWheelNames
            )
            if ($IsLegacyMonolith -or $IsSupersededWorkspaceWheel) {
                $EncodedLib = [Uri]::EscapeDataString($NameStr)
                $null = Invoke-FabricRequest -Method Delete `
                    -Uri "$FabricApi/workspaces/$WsId/environments/$($Environment.id)/staging/libraries?libraryToDelete=$EncodedLib" `
                    -Token $Token -SkillName 'spark-cli'
            }
        }

        foreach ($WheelArtifact in $ResolvedWheels) {
            $WheelFileName = [IO.Path]::GetFileName($WheelArtifact)
            $null = Invoke-FabricFileUpload `
                -Uri "$FabricApi/workspaces/$WsId/environments/$($Environment.id)/staging/libraries/$WheelFileName" `
                -FilePath $WheelArtifact -Token $Token -SkillName 'spark-cli' -Mode OctetStream
        }

        $null = Invoke-FabricFileUpload `
            -Uri "$FabricApi/workspaces/$WsId/environments/$($Environment.id)/staging/libraries/importExternalLibraries" `
            -FilePath $EnvironmentYmlPath -Token $Token -SkillName 'spark-cli' -Mode OctetStream

        $null = Invoke-FabricRequest -Method Post `
            -Uri "$FabricApi/workspaces/$WsId/environments/$($Environment.id)/staging/publish?beta=false" `
            -Token $Token -SkillName 'spark-cli'

        $FinalState = Wait-EnvironmentIdle -WorkspaceGuid $WsId -EnvironmentId $Environment.id -Token $Token
        if ($FinalState -ne 'Success') {
            throw "Environment publish ended in state '$FinalState' for $($Environment.id)."
        }
        $UploadedNames = ($ResolvedWheels | ForEach-Object { [IO.Path]::GetFileName($_) }) -join ', '
        Write-Host "Environment published successfully (Runtime 2.0 + $UploadedNames)."
    }

    # 3. Assessment Notebook bound to Lakehouse + Environment
    $NbPayloadPath = Join-Path $TempDir 'notebook-payload.json'
    & node $NotebookBuilder --workspace-id $WsId --lakehouse-id $Lakehouse.id `
        --lakehouse-name $Lakehouse.displayName --environment-id $Environment.id `
        --display-name $NotebookName --out $NbPayloadPath --force
    if ($LASTEXITCODE -ne 0) { throw 'Failed to build notebook payload.' }

    $Notebook = Publish-FabricDefinedItem -WorkspaceId $WsId -Collection 'notebooks' `
        -DisplayName $NotebookName -PayloadPath $NbPayloadPath -FolderId $FolderId `
        -AllowOverwrite -SkillName 'spark-cli' -Token $Token
    Write-Host "Notebook ($($Notebook.action)): $($Notebook.displayName) ($($Notebook.id))"

    $SourceNotebooks = [ordered]@{}
    foreach ($Definition in $SourceNotebookDefinitions) {
        $WrapperPayloadPath = Join-Path $TempDir (
            "notebook-$($Definition.family)-payload.json"
        )
        & node $NotebookBuilder --source $Definition.source `
            --workspace-id $WsId --lakehouse-id $Lakehouse.id `
            --lakehouse-name $Lakehouse.displayName `
            --environment-id $Environment.id `
            --display-name $Definition.displayName `
            --out $WrapperPayloadPath --force
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to build $($Definition.family) notebook payload."
        }
        $SourceNotebook = Publish-FabricDefinedItem -WorkspaceId $WsId `
            -Collection 'notebooks' -DisplayName $Definition.displayName `
            -PayloadPath $WrapperPayloadPath -FolderId $FolderId `
            -AllowOverwrite -SkillName 'spark-cli' -Token $Token
        $SourceNotebooks[$Definition.family] = $SourceNotebook
        Write-Host (
            "Notebook ($($SourceNotebook.action)): " +
            "$($SourceNotebook.displayName) ($($SourceNotebook.id))"
        )
    }

    # 4. Schema-on-first-deploy (idempotent 9-table Delta initialization)
    if (-not $SkipSchemaBootstrap) {
        $BootstrapBody = @{
            parameters = @(
                @{ name = 'INITIALIZE_SCHEMA_ONLY'; value = $true; type = 'Boolean' }
                @{ name = 'PERSIST_DELTA_TABLES'; value = $false; type = 'Boolean' }
                @{ name = 'CONFIRM_ASSESSMENT'; value = $false; type = 'Boolean' }
                @{ name = 'WRITE_REPORTS'; value = $false; type = 'Boolean' }
            )
        } | ConvertTo-Json -Depth 5 -Compress
        $JobResult = Invoke-FabricRequest -Method Post `
            -Uri "$FabricApi/workspaces/$WsId/notebooks/$($Notebook.id)/jobs/execute/instances?beta=false" `
            -Token $Token -SkillName 'spark-cli' -Body $BootstrapBody
        Write-Host "Schema bootstrap notebook run status: $($JobResult.status)"
    }

    $SemanticModel = $null
    $Report = $null
    $ReportUrl = $null
    $DatabricksReport = $null
    $DatabricksReportUrl = $null

    # 5. Optional Fabric Direct Lake semantic model
    if ($IncludeSemanticModel) {
        $LakehouseDetails = Invoke-FabricRequest -Method Get `
            -Uri "$FabricApi/workspaces/$WsId/lakehouses/$($Lakehouse.id)" `
            -Token $Token -SkillName 'onelake-catalog-cli'
        $DefaultSchema = [string]$LakehouseDetails.properties.defaultSchema
        $SmPayloadPath = Join-Path $TempDir 'semantic-model-payload.json'
        $SchemaArguments = if ([string]::IsNullOrWhiteSpace($DefaultSchema)) {
            @('--no-schema')
        }
        else {
            @('--schema-name', $DefaultSchema)
        }
        $SemanticModelArguments = @(
            $SemanticModelBuilder
            '--workspace-id'
            $WsId
            '--lakehouse-id'
            $Lakehouse.id
            '--display-name'
            $SemanticModelName
        ) + $SchemaArguments + @('--force', '--out', $SmPayloadPath)
        & node @SemanticModelArguments
        if ($LASTEXITCODE -ne 0) {
            throw 'Failed to build semantic model payload.'
        }
        $SemanticModel = Publish-FabricDefinedItem -WorkspaceId $WsId `
            -Collection 'semanticModels' -DisplayName $SemanticModelName `
            -PayloadPath $SmPayloadPath -FolderId $FolderId `
            -AllowOverwrite -SkillName 'semantic-model-authoring' -Token $Token
        Write-Host "Semantic Model ($($SemanticModel.action)): $($SemanticModel.displayName) ($($SemanticModel.id))"
    }

    # 6. Optional Fabric reports bound to the optional semantic model
    if ($IncludeFabricReport) {
        $RptPayloadPath = Join-Path $TempDir 'report-payload.json'
        & node $ReportBuilder --semantic-model-id $SemanticModel.id `
            --display-name $ReportName --out $RptPayloadPath --force
        if ($LASTEXITCODE -ne 0) {
            throw 'Failed to build Power BI report payload.'
        }
        $Report = Publish-FabricDefinedItem -WorkspaceId $WsId -Collection 'reports' `
            -DisplayName $ReportName -PayloadPath $RptPayloadPath `
            -FolderId $FolderId -AllowOverwrite -SkillName 'powerbi-report-cli' -Token $Token
        $ReportUrl = "https://app.fabric.microsoft.com/groups/$WsId/reports/$($Report.id)"
        Write-Host "Power BI Report ($($Report.action)): $($Report.displayName) ($($Report.id))"

        $DbxRptSourceDir = Join-Path $RepoRoot 'powerbi\Databricks Migration Assessment.Report'
        $DbxRptPayloadPath = Join-Path $TempDir 'databricks-report-payload.json'
        & node $ReportBuilder --semantic-model-id $SemanticModel.id `
            --source-dir $DbxRptSourceDir `
            --display-name $DatabricksReportName --out $DbxRptPayloadPath --force
        if ($LASTEXITCODE -ne 0) {
            throw 'Failed to build Databricks Power BI report payload.'
        }
        $DatabricksReport = Publish-FabricDefinedItem -WorkspaceId $WsId -Collection 'reports' `
            -DisplayName $DatabricksReportName -PayloadPath $DbxRptPayloadPath `
            -FolderId $FolderId -AllowOverwrite -SkillName 'powerbi-report-cli' -Token $Token
        $DatabricksReportUrl = "https://app.fabric.microsoft.com/groups/$WsId/reports/$($DatabricksReport.id)"
        Write-Host "Power BI Report ($($DatabricksReport.action)): $($DatabricksReport.displayName) ($($DatabricksReport.id))"
    }

    $Summary = [ordered]@{
        mode                = 'deployed'
        workspaceId         = $WsId
        workspaceName       = $Workspace.displayName
        folderId            = $FolderId
        folderName          = $FolderName
        lakehouseId         = $Lakehouse.id
        environmentId       = $Environment.id
        notebookId          = $Notebook.id
        sourceNotebookIds   = [ordered]@{
            alteryx     = $SourceNotebooks.alteryx.id
            informatica = $SourceNotebooks.informatica.id
            databricks  = $SourceNotebooks.databricks.id
        }
        semanticModelId     = if ($SemanticModel) { $SemanticModel.id } else { $null }
        reportId            = if ($Report) { $Report.id } else { $null }
        reportUrl           = $ReportUrl
        databricksReportId  = if ($DatabricksReport) { $DatabricksReport.id } else { $null }
        databricksReportUrl = $DatabricksReportUrl
    }
    if (-not [string]::IsNullOrWhiteSpace($OutputSummaryPath)) {
        $Summary | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $OutputSummaryPath -Encoding utf8
    }
    Write-Host ($Summary | ConvertTo-Json -Depth 10)
}
finally {
    if (Test-Path -LiteralPath $TempDir) {
        Remove-Item -LiteralPath $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
