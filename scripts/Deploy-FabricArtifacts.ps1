#!/usr/bin/env pwsh
# Copyright (c) Microsoft Corporation.
# Microsoft Confidential - Internal InnerSource Use Only.
#Requires -Version 7.0

<#
.SYNOPSIS
    Deploys generated Microsoft Fabric definitions.
.DESCRIPTION
    Selects target-prefixed create-item envelopes from generated-fabric-workflows,
    authenticates with a Microsoft Entra service principal, creates or updates
    Fabric items, and verifies the persisted definition parts.
.PARAMETER WorkspaceId
    Target Fabric workspace ID. Defaults to FABRIC_WORKSPACE_ID.
.PARAMETER ArtifactRoot
    Root containing generated workflow directories.
.PARAMETER Target
    Artifact type to deploy: Both, Bundle, Dataflow, Notebook, or DataPipeline.
.PARAMETER WorkflowFilter
    PowerShell wildcard matched against a workflow folder name or relative path.
.PARAMETER ConflictBehavior
    Behavior when an item with the same type and display name exists.
.PARAMETER UseAzCli
    Acquires the Fabric token from the current Azure CLI sign-in.
.PARAMETER UseBrowserLogin
    Opens the Azure CLI browser sign-in before acquiring a user token.
.PARAMETER TenantId
    Optional Microsoft Entra tenant for UseBrowserLogin. Defaults to AZURE_TENANT_ID.
.PARAMETER DryRun
    Validates and lists local envelopes without authenticating or mutating Fabric.
.PARAMETER BackupBeforeUpdate
    Optional folder for definition snapshots. Before each existing item is updated, its
    current definition is saved there (getDefinition). If the update or any later step of
    the run fails, every definition updated in this run is restored from its snapshot
    (updateDefinition) in reverse order. Items created by the failed run are not deleted.
    Snapshots contain item source; keep the folder outside source control.
.EXAMPLE
    ./scripts/Deploy-FabricArtifacts.ps1 -Target Dataflow `
        -WorkflowFilter 'alteryx-workflows/02_low_west_sample'
.EXAMPLE
    ./scripts/Deploy-FabricArtifacts.ps1 -WorkspaceId $env:FABRIC_WORKSPACE_ID `
        -UseBrowserLogin
.EXAMPLE
    ./scripts/Deploy-FabricArtifacts.ps1 -WorkspaceId $env:FABRIC_WORKSPACE_ID `
        -BackupBeforeUpdate ./.accelerator/fabric-definition-backups
.NOTES
    Supports Microsoft Entra Workload Identity Federation (OIDC via GitHub Actions,
    AZURE_FEDERATED_TOKEN_FILE, or AZURE_FEDERATED_TOKEN) with AZURE_CLIENT_ID and
    AZURE_TENANT_ID, or AZURE_CLIENT_SECRET as an optional fallback.
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [AllowEmptyString()]
    [ValidatePattern('^$|^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')]
    [string]$WorkspaceId = $env:FABRIC_WORKSPACE_ID,

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$ArtifactRoot = (Join-Path $PSScriptRoot '../generated-fabric-workflows'),

    [Parameter(Mandatory = $false)]
    [ValidateSet('Both', 'Bundle', 'Dataflow', 'Notebook', 'DataPipeline')]
    [string]$Target = 'Both',

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$WorkflowFilter = '*',

    [Parameter(Mandatory = $false)]
    [ValidateSet('Fail', 'Skip', 'Update')]
    [string]$ConflictBehavior = 'Update',

    [Parameter(Mandatory = $false)]
    [switch]$UseAzCli,

    [Parameter(Mandatory = $false)]
    [switch]$UseBrowserLogin,

    [Parameter(Mandatory = $false)]
    [string]$TenantId = $env:AZURE_TENANT_ID,

    [Parameter(Mandatory = $false)]
    [switch]$DryRun,

    [Parameter(Mandatory = $false)]
    [string]$BackupBeforeUpdate
)

$ErrorActionPreference = 'Stop'
$FabricApi = 'https://api.fabric.microsoft.com/v1'
$ArtifactTargets = @{
    Dataflow     = @{
        Collection       = 'dataflows'
        SkillName        = 'dataflows-cli'
        UpdateMetadata   = $true
        DefinitionFormat = ''
    }
    DataPipeline = @{
        Collection       = 'dataPipelines'
        SkillName        = 'dataflows-cli'
        UpdateMetadata   = $false
        DefinitionFormat = ''
    }
    Notebook     = @{
        Collection       = 'notebooks'
        SkillName        = 'spark-cli'
        UpdateMetadata   = $false
        DefinitionFormat = 'ipynb'
    }
}

Import-Module (Join-Path $PSScriptRoot 'FabricDeployment.psm1') -Force
Import-Module (Join-Path $PSScriptRoot 'FabricApi.psm1') -Force

#region Functions

function Get-DeploymentCandidates {
    <#
    .SYNOPSIS
        Loads and validates generated Fabric request envelopes.
    .OUTPUTS
        PSCustomObject deployment candidates.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Root,

        [Parameter(Mandatory = $true)]
        [ValidateSet('Both', 'Bundle', 'Dataflow', 'Notebook', 'DataPipeline')]
        [string]$SelectedTarget,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Filter
    )

    $ResolvedRoot = (Resolve-Path -LiteralPath $Root).Path
    $RepositoryRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
    $RepositoryPrefix = $RepositoryRoot + [IO.Path]::DirectorySeparatorChar
    if (
        $ResolvedRoot -ne $RepositoryRoot -and
        -not $ResolvedRoot.StartsWith($RepositoryPrefix, [StringComparison]::OrdinalIgnoreCase)
    ) {
        throw "ArtifactRoot must be inside the repository: $ResolvedRoot"
    }
    $Files = Get-ChildItem -LiteralPath $ResolvedRoot -Recurse -File |
        Where-Object {
            $_.Name -in @(
                'dataflow-create-item.json',
                'notebook-create-item.json',
                'pipeline-create-item.json'
            )
        }
    $Candidates = foreach ($File in $Files) {
        if ($File.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
            throw "Artifact envelope cannot be a symbolic link or reparse point: $($File.FullName)"
        }
        if ($File.Length -gt 10MB) {
            throw "Artifact envelope exceeds the 10 MB limit: $($File.FullName)"
        }
        $ItemTarget = if ($File.Name.StartsWith('dataflow-', [StringComparison]::OrdinalIgnoreCase)) {
            'Dataflow'
        }
        elseif ($File.Name.StartsWith('pipeline-', [StringComparison]::OrdinalIgnoreCase)) {
            'DataPipeline'
        }
        else {
            'Notebook'
        }
        if (
            $SelectedTarget -notin @('Both', 'Bundle') -and
            $SelectedTarget -ne $ItemTarget
        ) {
            continue
        }

        $RelativeDirectory = [IO.Path]::GetRelativePath(
            $ResolvedRoot,
            $File.Directory.FullName
        ).Replace('\', '/')
        $NormalizedFilter = $Filter.Replace('\', '/')
        $FilterValue = if ($NormalizedFilter.Contains('/')) {
            $RelativeDirectory
        }
        else {
            [IO.Path]::GetFileName($RelativeDirectory)
        }
        if ($FilterValue -notlike $NormalizedFilter) {
            continue
        }
        if (
            $SelectedTarget -eq 'Bundle' -and
            -not (Test-Path -LiteralPath (
                Join-Path $File.Directory.FullName 'deployment-bundle.json'
            ))
        ) {
            continue
        }

        $Payload = Get-Content -LiteralPath $File.FullName -Raw | ConvertFrom-Json
        if ($Payload.type -ne $ItemTarget) {
            throw "$($File.FullName) declares type '$($Payload.type)', expected '$ItemTarget'"
        }
        if ([string]::IsNullOrWhiteSpace($Payload.displayName)) {
            throw "$($File.FullName) has no displayName"
        }
        if (-not $Payload.definition.parts) {
            throw "$($File.FullName) has no definition parts"
        }

        $ExpectedParts = if ($ItemTarget -eq 'Dataflow') {
            @('mashup.pq', 'queryMetadata.json', '.platform')
        }
        elseif ($ItemTarget -eq 'DataPipeline') {
            @('pipeline-content.json', '.platform')
        }
        else {
            @('notebook-content.ipynb', '.platform')
        }
        $ActualParts = @($Payload.definition.parts.path)
        $MissingParts = @($ExpectedParts | Where-Object { $_ -notin $ActualParts })
        if ($MissingParts.Count -gt 0) {
            throw "$($File.FullName) is missing: $($MissingParts -join ', ')"
        }

        $RuntimeReady = $true
        $ValidationQueryNames = @()
        $RequiredBindings = @()
        if ($ItemTarget -eq 'Dataflow') {
            $Manifest = $null
            $ManifestPath = Join-Path $File.Directory.FullName 'dataflow-manifest.json'
            if (Test-Path -LiteralPath $ManifestPath) {
                $Manifest = Get-Content -LiteralPath $ManifestPath -Raw |
                    ConvertFrom-Json
                $RuntimeReady = [bool]$Manifest.runtime_ready
                $RequiredBindings = @($Manifest.required_bindings)
            }

            $MetadataPart = $Payload.definition.parts |
                Where-Object path -eq 'queryMetadata.json' |
                Select-Object -First 1
            $MetadataText = [Text.Encoding]::UTF8.GetString(
                [Convert]::FromBase64String([string]$MetadataPart.payload)
            )
            $Metadata = $MetadataText | ConvertFrom-Json
            $QueryProperties = @($Metadata.queriesMetadata.PSObject.Properties)
            $ValidationQueryNames = @(
                $QueryProperties |
                    Where-Object {
                        $_.Value.loadEnabled -ne $false -and
                        $_.Value.isHidden -ne $true
                    } |
                    ForEach-Object Name
            )
            if ($ValidationQueryNames.Count -eq 0 -and $Manifest -and $Manifest.loaded_queries) {
                $VisibleQueryNames = @(
                    $QueryProperties |
                        Where-Object { $_.Value.isHidden -ne $true } |
                        ForEach-Object Name
                )
                $ValidationQueryNames = @(
                    @($Manifest.loaded_queries) |
                        Where-Object { $_ -in $VisibleQueryNames }
                )
            }
            if ($ValidationQueryNames.Count -eq 0) {
                $ValidationQueryNames = @(
                    $QueryProperties |
                        Where-Object {
                            $_.Value.isHidden -ne $true -and
                            $_.Name -ne 'SourceBindings'
                        } |
                        ForEach-Object Name |
                        Select-Object -Last 1
                )
            }
            if ($ValidationQueryNames.Count -eq 0) {
                throw "$($File.FullName) has no Dataflow query to validate"
            }
        }

        [pscustomobject]@{
            Target            = $ItemTarget
            DisplayName       = [string]$Payload.displayName
            RelativeDirectory = $RelativeDirectory
            RequestPath       = $File.FullName
            Payload           = $Payload
            ExpectedParts     = $ExpectedParts
            RuntimeReady      = $RuntimeReady
            ValidationQueryNames = $ValidationQueryNames
            RequiredBindings  = $RequiredBindings
        }
    }

    $Duplicates = $Candidates |
        Group-Object -Property Target, DisplayName |
        Where-Object Count -gt 1
    if ($Duplicates) {
        throw "Duplicate target/displayName envelopes: $($Duplicates.Name -join '; ')"
    }
    $Order = @{ Dataflow = 0; Notebook = 1; DataPipeline = 2 }
    return $Candidates | Sort-Object `
        @{ Expression = { $Order[$_.Target] } }, RelativeDirectory
}

function Confirm-FabricDefinition {
    <#
    .SYNOPSIS
        Reads a persisted definition and validates its part paths.
    .OUTPUTS
        System.String definition part paths.
    #>
    [CmdletBinding()]
    [OutputType([string])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Workspace,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$ItemId,

        [Parameter(Mandatory = $true)]
        [ValidateSet('Dataflow', 'Notebook', 'DataPipeline')]
        [string]$ItemTarget,

        [Parameter(Mandatory = $true)]
        [string[]]$ExpectedParts,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token
    )

    $Settings = $ArtifactTargets[$ItemTarget]
    $Definition = Get-FabricItemDefinition -WorkspaceId $Workspace `
        -Collection $Settings.Collection -ItemId $ItemId `
        -Format $Settings.DefinitionFormat -Token $Token -SkillName $Settings.SkillName

    $PartPaths = @($Definition.definition.parts.path)
    $MissingParts = @($ExpectedParts | Where-Object { $_ -notin $PartPaths })
    if ($MissingParts.Count -gt 0) {
        throw "Item $ItemId readback is missing: $($MissingParts -join ', ')"
    }
    return $PartPaths
}

function Test-FabricDataflowQuery {
    <#
    .SYNOPSIS
        Validates a saved Dataflow query through executeQuery.
    .OUTPUTS
        System.String validation status.
    #>
    [CmdletBinding()]
    [OutputType([string])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Workspace,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$ItemId,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$QueryName,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token
    )

    $OutputPath = Join-Path ([IO.Path]::GetTempPath()) (
        "fabric-query-$([guid]::NewGuid().ToString('N')).arrow"
    )
    try {
        $Body = @{ QueryName = $QueryName } | ConvertTo-Json -Compress
        try {
            $null = Invoke-FabricRequest -Method Post `
                -Uri "$FabricApi/workspaces/$Workspace/dataflows/$ItemId/executeQuery" `
                -Token $Token -SkillName 'dataflows-cli' -Body $Body -OutFile $OutputPath
        }
        catch {
            throw "executeQuery failed for '$QueryName': $($_.Exception.Message)"
        }
        $Bytes = [IO.File]::ReadAllBytes($OutputPath)
        if ($Bytes.Length -lt 4) {
            throw 'executeQuery returned an empty or truncated response'
        }
        $Text = [Text.Encoding]::UTF8.GetString($Bytes)
        if ($Text.Contains('"Error"')) {
            throw 'executeQuery returned an embedded Power Query error'
        }
        if ([Convert]::ToHexString($Bytes[0..3]) -ne 'FFFFFFFF') {
            throw 'executeQuery did not return an Apache Arrow stream'
        }
        return 'SPNQueryValidated'
    }
    finally {
        Remove-Item -LiteralPath $OutputPath -Force -ErrorAction SilentlyContinue
    }
}

function Restore-FabricDeploymentBackups {
    <#
    .SYNOPSIS
        Restores definition snapshots taken by this run, newest first.
    .OUTPUTS
        System.String rollback summary.
    #>
    [CmdletBinding()]
    [OutputType([string])]
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyCollection()]
        [object[]]$Backups,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token
    )

    $Restored = 0
    $Failures = [Collections.Generic.List[string]]::new()
    for ($Index = $Backups.Count - 1; $Index -ge 0; $Index--) {
        $Entry = $Backups[$Index]
        try {
            $null = Restore-FabricItemDefinition -Path $Entry.Backup.Path `
                -Token $Token -SkillName $Entry.SkillName
            $Restored++
        }
        catch {
            $Failures.Add(
                "$($Entry.Backup.DisplayName) ($($Entry.Backup.ItemId)) from " +
                "$($Entry.Backup.Path): $($_.Exception.Message)"
            )
        }
    }
    $Summary = "Rolled back $Restored of $($Backups.Count) updated definition(s)."
    if ($Failures.Count -gt 0) {
        $Summary += " Restore manually with Restore-FabricItemDefinition: $($Failures -join '; ')"
    }
    return $Summary
}

function Invoke-FabricDeployment {
    <#
    .SYNOPSIS
        Creates or updates selected Fabric artifacts.
    .OUTPUTS
        PSCustomObject deployment results.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Workspace,

        [Parameter(Mandatory = $true)]
        [pscustomobject[]]$Candidates,

        [Parameter(Mandatory = $true)]
        [ValidateSet('Fail', 'Skip', 'Update')]
        [string]$OnConflict,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $false)]
        [string]$BackupDirectory
    )

    $ExistingByTarget = @{}
    $DeployedByDirectory = @{}
    $Backups = [Collections.Generic.List[object]]::new()
    foreach ($ItemTarget in @($Candidates.Target | Sort-Object -Unique)) {
        $Settings = $ArtifactTargets[$ItemTarget]
        $ExistingByTarget[$ItemTarget] = @(
            Get-FabricCollection -Uri "$FabricApi/workspaces/$Workspace/$($Settings.Collection)" `
                -Token $Token -SkillName $Settings.SkillName
        )
    }

    try {
        foreach ($Candidate in $Candidates) {
            $Settings = $ArtifactTargets[$Candidate.Target]
            $ExistingMatches = @(
                $ExistingByTarget[$Candidate.Target] |
                    Where-Object displayName -eq $Candidate.DisplayName
            )
            if ($ExistingMatches.Count -gt 1) {
                throw "Multiple $($Candidate.Target) items named '$($Candidate.DisplayName)' exist"
            }

            $DeploymentPayload = $Candidate.Payload |
                ConvertTo-Json -Depth 100 -Compress |
                ConvertFrom-Json
            if ($Candidate.Target -eq 'DataPipeline') {
                $Dependencies = $DeployedByDirectory[$Candidate.RelativeDirectory]
                $ContentPart = $DeploymentPayload.definition.parts |
                    Where-Object path -eq 'pipeline-content.json' |
                    Select-Object -First 1
                $Content = [Text.Encoding]::UTF8.GetString(
                    [Convert]::FromBase64String([string]$ContentPart.payload)
                )
                $NeedsDataflow = $Content.Contains('{{DATAFLOW_ITEM_ID}}')
                $NeedsNotebook = $Content.Contains('{{NOTEBOOK_ITEM_ID}}')
                if (
                    ($NeedsDataflow -and (-not $Dependencies -or -not $Dependencies.Dataflow)) -or
                    ($NeedsNotebook -and (-not $Dependencies -or -not $Dependencies.Notebook))
                ) {
                    throw "Pipeline dependencies were not deployed for '$($Candidate.RelativeDirectory)'"
                }
                $Content = $Content.Replace('{{WORKSPACE_ID}}', $Workspace)
                if ($NeedsDataflow) {
                    $Content = $Content.Replace(
                        '{{DATAFLOW_ITEM_ID}}',
                        [string]$Dependencies.Dataflow
                    )
                }
                if ($NeedsNotebook) {
                    $Content = $Content.Replace(
                        '{{NOTEBOOK_ITEM_ID}}',
                        [string]$Dependencies.Notebook
                    )
                }
                $ContentPart.payload = [Convert]::ToBase64String(
                    [Text.Encoding]::UTF8.GetBytes($Content)
                )
            }
            if (-not $DeployedByDirectory.ContainsKey($Candidate.RelativeDirectory)) {
                $DeployedByDirectory[$Candidate.RelativeDirectory] = @{}
            }
            $ExistingItem = if ($ExistingMatches.Count -eq 1) { $ExistingMatches[0] } else { $null }
            if ($null -ne $ExistingItem -and $OnConflict -eq 'Fail') {
                throw "$($Candidate.Target) '$($Candidate.DisplayName)' already exists"
            }
            if ($null -ne $ExistingItem -and $OnConflict -eq 'Skip') {
                $DeployedByDirectory[$Candidate.RelativeDirectory][$Candidate.Target] = (
                    [string]$ExistingItem.id
                )
                [pscustomobject]@{
                    Target      = $Candidate.Target
                    DisplayName = $Candidate.DisplayName
                    ItemId      = [string]$ExistingItem.id
                    Action      = 'Skipped'
                    Parts       = @()
                    RefreshStatus = 'NotRequested'
                }
                continue
            }

            $Deployed = Set-FabricItemDefinition -WorkspaceId $Workspace `
                -Collection $Settings.Collection -Payload $DeploymentPayload `
                -DisplayName $Candidate.DisplayName -ExistingItem $ExistingItem `
                -ConflictBehavior Update -UpdateMetadata:$Settings.UpdateMetadata `
                -CreateThroughItemsEndpoint -BackupDirectory $BackupDirectory `
                -DefinitionFormat $Settings.DefinitionFormat `
                -Token $Token -SkillName $Settings.SkillName
            $ItemId = [string]$Deployed.id
            if ($null -ne $Deployed.backup) {
                $Backups.Add([pscustomobject]@{
                    Backup    = $Deployed.backup
                    SkillName = $Settings.SkillName
                })
            }
            $Action = if ($Deployed.action -eq 'updated') { 'Updated' } else { 'Created' }
            if ($Action -eq 'Created') {
                $ExistingByTarget[$Candidate.Target] += [pscustomobject]@{
                    id          = $ItemId
                    displayName = $Candidate.DisplayName
                }
            }
            $DeployedByDirectory[$Candidate.RelativeDirectory][$Candidate.Target] = $ItemId

            $Parts = @(Confirm-FabricDefinition -Workspace $Workspace -ItemId $ItemId `
                -ItemTarget $Candidate.Target -ExpectedParts $Candidate.ExpectedParts `
                -Token $Token)
            $RefreshStatus = 'NotApplicable'
            if ($Candidate.Target -eq 'Dataflow') {
                if (-not $Candidate.RuntimeReady) {
                    $RefreshStatus = 'BindingsRequired'
                    Write-Warning (
                        "Dataflow definition deployed without runtime validation. " +
                        "Resolve required bindings first: " +
                        "$($Candidate.RequiredBindings -join ', ')"
                    )
                }
                else {
                    foreach ($QueryName in $Candidate.ValidationQueryNames) {
                        $null = Test-FabricDataflowQuery -Workspace $Workspace `
                            -ItemId $ItemId -QueryName $QueryName -Token $Token
                    }
                    $RefreshStatus = 'SPNQueriesValidated'
                    Write-Warning (
                        "Fabric blocks SPN-triggered Dataflow refresh. " +
                        "Saved queries were validated with executeQuery; refresh requires " +
                        "an authorized user or another supported orchestration identity."
                    )
                }
            }
            [pscustomobject]@{
                Target      = $Candidate.Target
                DisplayName = $Candidate.DisplayName
                ItemId      = $ItemId
                Action      = $Action
                Parts       = $Parts
                RefreshStatus = $RefreshStatus
            }
        }
    }
    catch {
        if ($Backups.Count -eq 0) {
            throw
        }
        $Rollback = Restore-FabricDeploymentBackups -Backups $Backups.ToArray() -Token $Token
        throw "$($_.Exception.Message) $Rollback"
    }
}

function Write-DeploymentSummary {
    <#
    .SYNOPSIS
        Writes deployment results to the GitHub step summary.
    .OUTPUTS
        None.
    #>
    [CmdletBinding()]
    [OutputType([void])]
    param(
        [Parameter(Mandatory = $true)]
        [pscustomobject[]]$Results,

        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string]$Workspace,

        [Parameter(Mandatory = $true)]
        [bool]$IsDryRun
    )

    if ([string]::IsNullOrWhiteSpace($env:GITHUB_STEP_SUMMARY)) {
        return
    }
    $Rows = @(
        '# Fabric artifact deployment'
        ''
        "* Workspace: ``$Workspace``"
        "* Dry run: ``$IsDryRun``"
        ''
        '| Target | Display name | Action | Item ID | Runtime validation |'
        '|--------|--------------|--------|---------|--------------------|'
        foreach ($Result in $Results) {
            "| $($Result.Target) | $($Result.DisplayName) | $($Result.Action) | $($Result.ItemId) | $($Result.RefreshStatus) |"
        }
        ''
    )
    Add-Content -LiteralPath $env:GITHUB_STEP_SUMMARY -Value $Rows -Encoding utf8
}

#endregion Functions

#region Main Execution

if ($MyInvocation.InvocationName -ne '.') {
    try {
        if ($UseAzCli -and $UseBrowserLogin) {
            throw 'Use either -UseAzCli or -UseBrowserLogin, not both.'
        }
        $Candidates = @(
            Get-DeploymentCandidates -Root $ArtifactRoot -SelectedTarget $Target `
                -Filter $WorkflowFilter
        )
        if ($Candidates.Count -eq 0) {
            throw "No deployable envelopes matched target '$Target' and filter '$WorkflowFilter'"
        }

        if ($DryRun) {
            $Results = @(
                foreach ($Candidate in $Candidates) {
                    [pscustomobject]@{
                        Target      = $Candidate.Target
                        DisplayName = $Candidate.DisplayName
                        ItemId      = ''
                        Action      = 'WouldDeploy'
                        Parts       = $Candidate.ExpectedParts
                        RefreshStatus = if (
                            $Candidate.Target -eq 'Dataflow' -and
                            -not $Candidate.RuntimeReady
                        ) {
                            'BindingsRequired'
                        }
                        elseif ($Candidate.Target -eq 'Dataflow') {
                            'WouldValidateQueries'
                        }
                        else {
                            'NotApplicable'
                        }
                    }
                }
            )
        }
        else {
            if ([string]::IsNullOrWhiteSpace($WorkspaceId)) {
                throw 'WorkspaceId or FABRIC_WORKSPACE_ID is required'
            }
            # Parameter validation does not run on the FABRIC_WORKSPACE_ID default.
            Assert-FabricGuid -Name 'WorkspaceId or FABRIC_WORKSPACE_ID' -Value $WorkspaceId
            $BackupDirectory = ''
            if (-not [string]::IsNullOrWhiteSpace($BackupBeforeUpdate)) {
                $BackupDirectory = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
                    $BackupBeforeUpdate
                )
                $null = New-Item -ItemType Directory -Path $BackupDirectory -Force
            }
            $AccessToken = Get-FabricAccessToken -UseAzCli:$UseAzCli `
                -UseBrowserLogin:$UseBrowserLogin -TenantId $TenantId
            $Results = @(
                Invoke-FabricDeployment -Workspace $WorkspaceId -Candidates $Candidates `
                    -OnConflict $ConflictBehavior -Token $AccessToken `
                    -BackupDirectory $BackupDirectory
            )
        }

        Write-DeploymentSummary -Results $Results -Workspace $WorkspaceId `
            -IsDryRun $DryRun.IsPresent
        $Results | ConvertTo-Json -Depth 10
    }
    catch {
        Write-Error -ErrorAction Continue "Fabric artifact deployment failed: $($_.Exception.Message)"
        exit 1
    }
}

#endregion Main Execution
