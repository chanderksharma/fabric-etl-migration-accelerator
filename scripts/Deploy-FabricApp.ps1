#!/usr/bin/env pwsh
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#Requires -Version 7.0

<#
.SYNOPSIS
    Deploys and configures the Fabric analyst app.
.DESCRIPTION
    Resolves an existing workspace, Lakehouse, Notebook, and Fabric semantic
    model, builds the static app and User Data Functions, deploys them through
    Rayfin, configures required secrets, and moves the AppBackend into the
    requested workspace folder.
.PARAMETER WorkspaceName
    Existing Fabric workspace display name.
.PARAMETER WorkspaceId
    Existing Fabric workspace GUID.
.PARAMETER FolderName
    Existing or new workspace folder for the AppBackend.
.PARAMETER LakehouseName
    Existing assessment Lakehouse display name.
.PARAMETER NotebookName
    Existing assessment Notebook display name.
.PARAMETER SemanticModelName
    Existing Fabric semantic model used by the app connector.
.PARAMETER ReportId
    Optional Fabric report GUID exposed as the app's report link.
.PARAMETER AppName
    Fabric AppBackend display name.
.PARAMETER DeploymentOperatorIds
    Optional comma-separated Rayfin caller IDs authorized for CI dispatch.
    Sets the DEPLOYMENT_OPERATOR_IDS app secret. When omitted, the secret is
    left unchanged.
.PARAMETER AssessmentOperatorIds
    Optional comma-separated Rayfin caller IDs authorized to upload or import
    workflows and to start or cancel assessment runs. Sets the
    ASSESSMENT_OPERATOR_IDS app secret. When omitted, the secret is left
    unchanged; the app fails closed, so no caller can run assessments until it
    is set.
.PARAMETER AssessmentJobHandleKey
    Optional HMAC key (at least 32 bytes) that signs the caller-bound assessment
    job handles. Sets the ASSESSMENT_JOB_HANDLE_KEY app secret. Defaults to the
    ASSESSMENT_JOB_HANDLE_KEY environment variable. When neither is provided,
    the secret is left unchanged and the app derives a separate key from
    DEPLOYMENT_CONFIRMATION_KEY.
.PARAMETER UseAzCli
    Reuses the current Azure CLI session for Fabric discovery.
.PARAMETER UseBrowserLogin
    Opens browser authentication before Fabric discovery.
.PARAMETER DryRun
    Builds and validates local app assets without calling Fabric or Rayfin.
.EXAMPLE
    ./scripts/Deploy-FabricApp.ps1 -WorkspaceName fabric-dev -UseAzCli
.EXAMPLE
    ./scripts/Deploy-FabricApp.ps1 -WorkspaceName fabric-dev -UseAzCli `
        -AssessmentOperatorIds '<caller-id-1>,<caller-id-2>' `
        -DeploymentOperatorIds '<caller-id-1>'
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$WorkspaceName,

    [Parameter(Mandatory = $false)]
    [string]$WorkspaceId,

    [Parameter(Mandatory = $false)]
    [string]$FolderName = 'FEMA',

    [Parameter(Mandatory = $false)]
    [string]$LakehouseName = 'ETL_Migration_Assessment_Lakehouse',

    [Parameter(Mandatory = $false)]
    [string]$NotebookName = 'ETL Migration Assessment',

    [Parameter(Mandatory = $false)]
    [string]$SemanticModelName = 'ETL Migration Assessment Model',

    [Parameter(Mandatory = $false)]
    [string]$ReportId,

    [Parameter(Mandatory = $false)]
    [string]$AppName = 'fema-etl-migration-app',

    [Parameter(Mandatory = $false)]
    [string]$DeploymentOperatorIds,

    [Parameter(Mandatory = $false)]
    [switch]$UseAzCli,

    [Parameter(Mandatory = $false)]
    [switch]$UseBrowserLogin,

    [Parameter(Mandatory = $false)]
    [string]$TenantId = $env:AZURE_TENANT_ID,

    [Parameter(Mandatory = $false)]
    [string]$OutputSummaryPath,

    [Parameter(Mandatory = $false)]
    [switch]$DryRun,

    [Parameter(Mandatory = $false)]
    [string]$AssessmentOperatorIds,

    [Parameter(Mandatory = $false)]
    [securestring]$AssessmentJobHandleKey
)

$ErrorActionPreference = 'Stop'
$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$AppDirectory = Join-Path $RepoRoot 'apps\etl-migration-assessment-app'

Import-Module (Join-Path $PSScriptRoot 'FabricDeployment.psm1') -Force
Import-Module (Join-Path $PSScriptRoot 'FabricApi.psm1') -Force

function New-RandomSecretHex {
    [CmdletBinding()]
    [OutputType([string])]
    param()

    $Bytes = [byte[]]::new(32)
    [Security.Cryptography.RandomNumberGenerator]::Fill($Bytes)
    return ([Convert]::ToHexString($Bytes)).ToLowerInvariant()
}

function Restore-RecordedFabricAppIfRecoverable {
    [CmdletBinding()]
    [OutputType([bool])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$WorkspaceGuid,

        [Parameter(Mandatory = $true)]
        [string]$WorkspaceDisplayName,

        [Parameter(Mandatory = $true)]
        [string]$ApplicationDirectory,

        [Parameter(Mandatory = $true)]
        [string]$ApplicationName,

        [Parameter(Mandatory = $true)]
        [string]$Token
    )

    $RegistryPath = Join-Path $ApplicationDirectory 'rayfin\.deployments.json'
    if (-not (Test-Path -LiteralPath $RegistryPath)) {
        return $false
    }
    $Registry = Get-Content -LiteralPath $RegistryPath -Raw | ConvertFrom-Json
    $Deployment = $Registry.deployments.$WorkspaceDisplayName
    if (
        -not $Deployment -or
        [string]$Deployment.fabricWorkspaceId -ne $WorkspaceGuid -or
        [string]$Deployment.itemName -cne $ApplicationName
    ) {
        return $false
    }
    $RecordedId = [string]$Deployment.fabricItemId
    $ParsedId = [guid]::Empty
    if (-not [guid]::TryParse($RecordedId, [ref]$ParsedId)) {
        return $false
    }

    try {
        $ExistingItem = Invoke-FabricRequest -Method Get `
            -Uri "https://api.fabric.microsoft.com/v1/workspaces/$WorkspaceGuid/items/$RecordedId" `
            -Token $Token -SkillName 'fabric-app-dev'
        if (
            [string]$ExistingItem.id -eq $RecordedId -and
            [string]$ExistingItem.displayName -ceq $ApplicationName -and
            [string]$ExistingItem.type -eq 'AppBackend'
        ) {
            return $false
        }
    }
    catch {
        if ($_.Exception.Message -notmatch 'Fabric request failed \(404\)') {
            throw
        }
    }

    $Recoverable = Invoke-FabricRequest -Method Get `
        -Uri "https://api.fabric.microsoft.com/v1/workspaces/$WorkspaceGuid/recoverableItems?type=AppBackend&recoverableByMe=true" `
        -Token $Token -SkillName 'fabric-app-dev'
    $Match = @(
        $Recoverable.value | Where-Object {
            [string]$_.id -eq $RecordedId -and
            [string]$_.displayName -ceq $ApplicationName -and
            [string]$_.type -eq 'AppBackend'
        }
    ) | Select-Object -First 1
    if (-not $Match) {
        return $false
    }

    Write-Host "Restoring deleted Fabric App backend: $ApplicationName ($RecordedId)"
    Invoke-FabricRequest -Method Post `
        -Uri "https://api.fabric.microsoft.com/v1/workspaces/$WorkspaceGuid/recoverableItems/$RecordedId/recover" `
        -Token $Token -SkillName 'fabric-app-dev' -Body '{}' | Out-Null
    return $true
}

if ($UseAzCli -and $UseBrowserLogin) {
    throw 'Use either -UseAzCli or -UseBrowserLogin, not both.'
}
$JobHandleKey = if ($AssessmentJobHandleKey) {
    ConvertFrom-SecureString -SecureString $AssessmentJobHandleKey -AsPlainText
}
else {
    [string]$env:ASSESSMENT_JOB_HANDLE_KEY
}
if (
    -not [string]::IsNullOrWhiteSpace($JobHandleKey) -and
    [Text.Encoding]::UTF8.GetByteCount($JobHandleKey) -lt 32
) {
    throw 'ASSESSMENT_JOB_HANDLE_KEY must be at least 32 bytes.'
}
foreach ($RequiredPath in @(
    $AppDirectory
    (Join-Path $AppDirectory 'rayfin\functions\host.json')
)) {
    if (-not (Test-Path -LiteralPath $RequiredPath)) {
        throw "Required Fabric App asset missing: $RequiredPath"
    }
}

if ($DryRun) {
    Push-Location $AppDirectory
    try {
        & npm run build:fabric
        if ($LASTEXITCODE -ne 0) { throw 'Fabric app build failed.' }
        & npm --prefix rayfin/functions run build
        if ($LASTEXITCODE -ne 0) { throw 'Fabric app functions build failed.' }
    }
    finally {
        Pop-Location
    }
    $Summary = [ordered]@{
        mode              = 'dry-run'
        workspace         = $WorkspaceName
        appName           = $AppName
        semanticModelName = $SemanticModelName
        assetsValidated   = $true
    }
}
else {
    $Token = Get-FabricAccessToken -AllowAzCliFallback -UseAzCli:$UseAzCli `
        -UseBrowserLogin:$UseBrowserLogin -TenantId $TenantId
    $Workspace = Resolve-FabricWorkspace -WorkspaceName $WorkspaceName `
        -WorkspaceId $WorkspaceId -Token $Token -SkillName 'fabric-app-dev'
    Restore-RecordedFabricAppIfRecoverable -WorkspaceGuid $Workspace.id `
        -WorkspaceDisplayName $Workspace.displayName `
        -ApplicationDirectory $AppDirectory -ApplicationName $AppName `
        -Token $Token | Out-Null
    $Lakehouse = Resolve-FabricItem -WorkspaceId $Workspace.id `
        -Collection lakehouses -DisplayName $LakehouseName -Token $Token `
        -SkillName 'fabric-app-dev'
    $Notebook = Resolve-FabricItem -WorkspaceId $Workspace.id `
        -Collection notebooks -DisplayName $NotebookName -Token $Token `
        -SkillName 'fabric-app-dev'
    $SemanticModel = Resolve-FabricItem -WorkspaceId $Workspace.id `
        -Collection semanticModels -DisplayName $SemanticModelName -Token $Token `
        -SkillName 'fabric-app-dev'
    $Folder = if ([string]::IsNullOrWhiteSpace($FolderName)) {
        $null
    }
    else {
        Resolve-OrCreateFabricFolderPath -WorkspaceId $Workspace.id `
            -FolderPath $FolderName -Token $Token -SkillName 'fabric-app-dev'
    }
    $ReportUrl = if ([string]::IsNullOrWhiteSpace($ReportId)) {
        ''
    }
    else {
        "https://app.fabric.microsoft.com/groups/$($Workspace.id)/reports/$ReportId"
    }

    Push-Location $AppDirectory
    try {
        $env:FABRIC_WORKSPACE_ID = $Workspace.id
        $env:FABRIC_SEMANTIC_MODEL_ID = $SemanticModel.id
        $env:VITE_REPORT_URL = $ReportUrl
        & npm run build:fabric
        if ($LASTEXITCODE -ne 0) { throw 'Fabric app build failed.' }
        & npm --prefix rayfin/functions run build
        if ($LASTEXITCODE -ne 0) { throw 'Fabric app functions build failed.' }
        & npx rayfin up --workspace $Workspace.displayName --item-name $AppName --yes
        if ($LASTEXITCODE -ne 0) { throw 'Rayfin deployment failed.' }

        $ConfirmKey = if ($env:DEPLOYMENT_CONFIRMATION_KEY) {
            $env:DEPLOYMENT_CONFIRMATION_KEY
        }
        else {
            New-RandomSecretHex
        }
        if ([Text.Encoding]::UTF8.GetByteCount($ConfirmKey) -lt 32) {
            throw 'DEPLOYMENT_CONFIRMATION_KEY must be at least 32 bytes.'
        }
        $Secrets = [ordered]@{
            FABRIC_WORKSPACE_ID         = $Workspace.id
            FABRIC_LAKEHOUSE_ID         = $Lakehouse.id
            FABRIC_NOTEBOOK_ID          = $Notebook.id
            DEPLOYMENT_CONFIRMATION_KEY = $ConfirmKey
        }
        if (-not [string]::IsNullOrWhiteSpace($DeploymentOperatorIds)) {
            $Secrets['DEPLOYMENT_OPERATOR_IDS'] = $DeploymentOperatorIds
        }
        if (-not [string]::IsNullOrWhiteSpace($AssessmentOperatorIds)) {
            $Secrets['ASSESSMENT_OPERATOR_IDS'] = $AssessmentOperatorIds
        }
        else {
            Write-Warning (
                '-AssessmentOperatorIds was not provided, so the ASSESSMENT_OPERATOR_IDS ' +
                'app secret is unchanged. If it was never set, no caller can run assessments.'
            )
        }
        if (-not [string]::IsNullOrWhiteSpace($JobHandleKey)) {
            $Secrets['ASSESSMENT_JOB_HANDLE_KEY'] = $JobHandleKey
        }
        foreach ($SecretName in $Secrets.Keys) {
            $Secrets[$SecretName] | & npx rayfin secret set $SecretName --stdin
            if ($LASTEXITCODE -ne 0) {
                throw "Fabric App secret configuration failed for $SecretName."
            }
        }

        $RegistryPath = Join-Path $AppDirectory 'rayfin\.deployments.json'
        $Registry = Get-Content -LiteralPath $RegistryPath -Raw | ConvertFrom-Json
        $Active = [string]$Registry.active
        $AppId = [string]$Registry.deployments.$Active.fabricItemId
    }
    finally {
        Pop-Location
    }

    if ($Folder -and $AppId) {
        $Items = Invoke-FabricRequest -Method Get `
            -Uri "https://api.fabric.microsoft.com/v1/workspaces/$($Workspace.id)/items" `
            -Token $Token -SkillName 'fabric-app-dev'
        $AppItem = @($Items.value | Where-Object { [string]$_.id -eq $AppId }) |
            Select-Object -First 1
        Move-FabricItemToFolder -WorkspaceId $Workspace.id -ItemId $AppId `
            -CurrentFolderId ([string]$AppItem.folderId) `
            -TargetFolderId $Folder.id -Token $Token -SkillName 'fabric-app-dev'
    }
    $Summary = [ordered]@{
        mode            = 'deployed'
        workspaceId     = $Workspace.id
        lakehouseId     = $Lakehouse.id
        notebookId      = $Notebook.id
        semanticModelId = $SemanticModel.id
        reportUrl       = $ReportUrl
        fabricAppId     = $AppId
    }
}

if ($OutputSummaryPath) {
    $Summary | ConvertTo-Json -Depth 10 |
        Set-Content -LiteralPath $OutputSummaryPath -Encoding utf8
}
Write-Host ($Summary | ConvertTo-Json -Depth 10)
