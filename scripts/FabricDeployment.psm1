# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT

# FabricDeployment.psm1
# Purpose: The shared Fabric resource layer: GUID validation, paginated collections, workspace,
# folder and item resolution, create-or-update definition deployment, and definition
# backup/restore. Every HTTP call goes through Invoke-FabricRequest in FabricApi.psm1.

#Requires -Version 7.0

$script:FabricApi = 'https://api.fabric.microsoft.com/v1'
$script:CanonicalGuidPattern = '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\z'
$script:CollectionPattern = '^[A-Za-z]+$'
$script:DefinitionSnapshotSchemaVersion = 1

Import-Module (Join-Path $PSScriptRoot 'FabricApi.psm1') -Force

function Test-FabricGuid {
    <#
    .SYNOPSIS
        Tests whether a value is a canonical, non-empty Fabric resource GUID.
    .OUTPUTS
        System.Boolean.
    #>
    [CmdletBinding()]
    [OutputType([bool])]
    param(
        [Parameter(Mandatory = $false)]
        [AllowNull()]
        [AllowEmptyString()]
        [string]$Value
    )

    return (
        -not [string]::IsNullOrEmpty($Value) -and
        $Value -match $script:CanonicalGuidPattern -and
        [guid]$Value -ne [guid]::Empty
    )
}

function Assert-FabricGuid {
    <#
    .SYNOPSIS
        Validates a required Fabric resource ID before it is used in a URI or file name.
    .OUTPUTS
        None.
    #>
    [CmdletBinding()]
    [OutputType([void])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Name,

        [Parameter(Mandatory = $true)]
        [AllowNull()]
        [AllowEmptyString()]
        [string]$Value
    )

    if (-not (Test-FabricGuid -Value $Value)) {
        if ([string]::IsNullOrEmpty($Value)) {
            throw "$Name must be a non-empty GUID"
        }
        throw "$Name must be a non-empty GUID: $Value"
    }
}

function Get-FabricCollection {
    <#
    .SYNOPSIS
        Reads every page from a Fabric collection endpoint.
    .DESCRIPTION
        Follows continuationUri only when it is an absolute https URI for the same collection
        path without user info, and rejects repeated page URIs.
    .PARAMETER ResourceLabel
        Optional label used in validation errors, for example 'provisioning'.
    .PARAMETER RequireDisplayName
        Rejects entries without a non-empty string displayName.
    .OUTPUTS
        Fabric collection entries.
    #>
    [CmdletBinding()]
    [OutputType([object])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Uri,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName,

        [Parameter(Mandatory = $false)]
        [ValidatePattern('^[a-z-]*$')]
        [string]$ResourceLabel,

        [Parameter(Mandatory = $false)]
        [switch]$RequireDisplayName
    )

    $Label = if ([string]::IsNullOrEmpty($ResourceLabel)) { '' } else { "$ResourceLabel " }
    $EntryLabel = if ([string]::IsNullOrEmpty($ResourceLabel)) { 'collection ' } else { $Label }
    $CollectionUri = $null
    if (-not [Uri]::TryCreate($Uri, [UriKind]::Absolute, [ref]$CollectionUri)) {
        throw "Fabric collection URI must be absolute: $Uri"
    }
    $CollectionPath = $CollectionUri.GetLeftPart([UriPartial]::Path)
    $NextUri = $Uri
    $Visited = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    while (-not [string]::IsNullOrWhiteSpace($NextUri)) {
        $PageUri = $null
        if (
            -not [Uri]::TryCreate($NextUri, [UriKind]::Absolute, [ref]$PageUri) -or
            $PageUri.Scheme -ne 'https' -or
            -not [string]::IsNullOrEmpty($PageUri.UserInfo) -or
            $PageUri.GetLeftPart([UriPartial]::Path) -cne $CollectionPath -or
            -not $Visited.Add($NextUri)
        ) {
            throw "Fabric returned an invalid or repeated ${Label}page URI"
        }
        $Page = Invoke-FabricRequest -Method Get -Uri $NextUri `
            -Token $Token -SkillName $SkillName
        if ($null -eq $Page -or $Page.value -isnot [array]) {
            throw "Fabric returned an invalid ${Label}collection"
        }
        foreach ($Entry in @($Page.value)) {
            if (
                $RequireDisplayName -and (
                    $Entry.displayName -isnot [string] -or
                    [string]::IsNullOrWhiteSpace($Entry.displayName)
                )
            ) {
                throw "Fabric returned a ${EntryLabel}entry without a display name"
            }
            $Entry
        }
        $NextUri = [string]$Page.continuationUri
    }
}

function Resolve-FabricWorkspace {
    <#
    .SYNOPSIS
        Resolves one Fabric workspace by exact name or GUID, optionally creating it by name.
    .OUTPUTS
        Fabric workspace metadata.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $false)]
        [string]$WorkspaceName,

        [Parameter(Mandatory = $false)]
        [string]$WorkspaceId,

        [Parameter(Mandatory = $false)]
        [switch]$CreateIfMissing,

        [Parameter(Mandatory = $false)]
        [string]$CapacityId,

        [Parameter(Mandatory = $false)]
        [string]$Description = 'Microsoft Fabric ETL Migration Accelerator workspace',

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName
    )

    if (
        -not [string]::IsNullOrWhiteSpace($WorkspaceName) -and
        -not [string]::IsNullOrWhiteSpace($WorkspaceId)
    ) {
        throw 'Provide either -WorkspaceName or -WorkspaceId, not both.'
    }
    if (
        [string]::IsNullOrWhiteSpace($WorkspaceName) -and
        [string]::IsNullOrWhiteSpace($WorkspaceId)
    ) {
        $WorkspaceId = $env:FABRIC_WORKSPACE_ID
    }
    if (-not [string]::IsNullOrWhiteSpace($WorkspaceId)) {
        Assert-FabricGuid -Name 'WorkspaceId' -Value $WorkspaceId
        $Workspace = Invoke-FabricRequest -Method Get `
            -Uri "$script:FabricApi/workspaces/$WorkspaceId" `
            -Token $Token -SkillName $SkillName
        return [pscustomobject]@{
            id          = [string]$Workspace.id
            displayName = [string]$Workspace.displayName
        }
    }
    if ([string]::IsNullOrWhiteSpace($WorkspaceName)) {
        throw 'Provide -WorkspaceName or -WorkspaceId (or set FABRIC_WORKSPACE_ID).'
    }

    $WorkspaceMatches = @(
        Get-FabricCollection -Uri "$script:FabricApi/workspaces" `
            -Token $Token -SkillName $SkillName |
            Where-Object { $_.displayName -ceq $WorkspaceName }
    )
    if ($WorkspaceMatches.Count -gt 1) {
        throw "Multiple workspaces matched exact displayName '$WorkspaceName'."
    }
    if ($WorkspaceMatches.Count -eq 1) {
        return [pscustomobject]@{
            id          = [string]$WorkspaceMatches[0].id
            displayName = [string]$WorkspaceMatches[0].displayName
        }
    }
    if (-not $CreateIfMissing) {
        throw "Workspace '$WorkspaceName' was not found. Create it first, or request workspace creation with a capacity ID."
    }
    if (-not (Test-FabricGuid -Value $CapacityId)) {
        throw 'Provide a valid -CapacityId GUID when creating a new workspace.'
    }

    $CreateBody = @{
        displayName = $WorkspaceName
        capacityId  = $CapacityId
        description = $Description
    } | ConvertTo-Json -Compress
    $Created = Invoke-FabricRequest -Method Post -Uri "$script:FabricApi/workspaces" `
        -Token $Token -SkillName $SkillName -Body $CreateBody
    return [pscustomobject]@{
        id          = [string]$Created.id
        displayName = [string]$Created.displayName
    }
}

function Resolve-FabricItem {
    <#
    .SYNOPSIS
        Resolves one Fabric item by exact name or GUID, optionally creating it by name.
    .DESCRIPTION
        Without CreateIfMissing, returns the existing item metadata and fails unless exactly
        one item matches. With CreateIfMissing, reuses (and moves into FolderId) the single
        exact match or creates the item, and returns id, displayName and action
        ('reused' or 'created').
    .OUTPUTS
        Fabric item metadata.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$WorkspaceId,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[A-Za-z]+$')]
        [string]$Collection,

        [Parameter(Mandatory = $false)]
        [string]$DisplayName,

        [Parameter(Mandatory = $false)]
        [string]$ItemId,

        [Parameter(Mandatory = $false)]
        [switch]$CreateIfMissing,

        [Parameter(Mandatory = $false)]
        [string]$Description,

        [Parameter(Mandatory = $false)]
        [string]$FolderId,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName
    )

    if (
        -not [string]::IsNullOrWhiteSpace($DisplayName) -and
        -not [string]::IsNullOrWhiteSpace($ItemId)
    ) {
        throw 'Provide an item display name or item ID, not both.'
    }
    if (-not [string]::IsNullOrWhiteSpace($ItemId)) {
        if ($CreateIfMissing) {
            throw 'CreateIfMissing requires an item display name.'
        }
        Assert-FabricGuid -Name 'ItemId' -Value $ItemId
        return Invoke-FabricRequest -Method Get `
            -Uri "$script:FabricApi/workspaces/$WorkspaceId/$Collection/$ItemId" `
            -Token $Token -SkillName $SkillName
    }
    if ([string]::IsNullOrWhiteSpace($DisplayName)) {
        throw 'Provide an item display name or item ID.'
    }

    $CollectionUri = "$script:FabricApi/workspaces/$WorkspaceId/$Collection"
    $ItemMatches = @(
        Get-FabricCollection -Uri $CollectionUri -Token $Token -SkillName $SkillName |
            Where-Object { $_.displayName -ceq $DisplayName }
    )
    if (-not $CreateIfMissing) {
        if ($ItemMatches.Count -ne 1) {
            throw "Expected one $Collection item named '$DisplayName'; found $($ItemMatches.Count)."
        }
        return $ItemMatches[0]
    }

    if ($ItemMatches.Count -gt 1) {
        throw "Multiple $Collection items matched exact displayName '$DisplayName'."
    }
    if ($ItemMatches.Count -eq 1) {
        $Existing = $ItemMatches[0]
        Move-FabricItemToFolder -WorkspaceId $WorkspaceId -ItemId ([string]$Existing.id) `
            -CurrentFolderId ([string]$Existing.folderId) -TargetFolderId $FolderId `
            -Token $Token -SkillName 'onelake-catalog-cli'
        return [pscustomobject]@{
            id          = [string]$Existing.id
            displayName = [string]$Existing.displayName
            action      = 'reused'
        }
    }

    $CreateBody = [ordered]@{ displayName = $DisplayName }
    if (-not [string]::IsNullOrWhiteSpace($Description)) {
        $CreateBody['description'] = $Description
    }
    if (-not [string]::IsNullOrWhiteSpace($FolderId)) {
        $CreateBody['folderId'] = $FolderId
    }
    $Created = Invoke-FabricRequest -Method Post -Uri $CollectionUri `
        -Token $Token -SkillName $SkillName -Body ($CreateBody | ConvertTo-Json -Compress)
    $Resolved = Resolve-FabricCreatedItem -Created $Created -CollectionUri $CollectionUri `
        -Collection $Collection -DisplayName $DisplayName -Token $Token -SkillName $SkillName
    return [pscustomobject]@{
        id          = $Resolved.id
        displayName = $Resolved.displayName
        action      = 'created'
    }
}

function Resolve-FabricCreatedItem {
    <#
    .SYNOPSIS
        Returns a created item's ID, re-reading the collection when creation ran as an LRO.
    .OUTPUTS
        PSCustomObject with id and displayName.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $false)]
        [AllowNull()]
        [object]$Created,

        [Parameter(Mandatory = $true)]
        [string]$CollectionUri,

        [Parameter(Mandatory = $true)]
        [string]$Collection,

        [Parameter(Mandatory = $true)]
        [string]$DisplayName,

        [Parameter(Mandatory = $true)]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [string]$SkillName
    )

    if ($null -ne $Created -and -not [string]::IsNullOrWhiteSpace([string]$Created.id)) {
        return [pscustomobject]@{
            id          = [string]$Created.id
            displayName = [string]$Created.displayName
        }
    }
    $CreatedMatches = @(
        Get-FabricCollection -Uri $CollectionUri -Token $Token -SkillName $SkillName |
            Where-Object { $_.displayName -ceq $DisplayName }
    )
    if ($CreatedMatches.Count -ne 1) {
        throw "Created $Collection item '$DisplayName' could not be resolved."
    }
    return [pscustomobject]@{
        id          = [string]$CreatedMatches[0].id
        displayName = [string]$CreatedMatches[0].displayName
    }
}

function Resolve-OrCreateFabricFolderPath {
    <#
    .SYNOPSIS
        Resolves or creates a slash-delimited Fabric workspace folder path.
    .OUTPUTS
        The final folder metadata, or null for the workspace root.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$WorkspaceId,

        [Parameter(Mandatory = $false)]
        [AllowEmptyString()]
        [string]$FolderPath,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName
    )

    $Segments = @(
        $FolderPath.Replace('\', '/').Split('/') |
            ForEach-Object { $_.Trim() } |
            Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
    )
    if ($Segments.Count -eq 0) {
        return $null
    }

    $Folders = @(
        Get-FabricCollection -Uri "$script:FabricApi/workspaces/$WorkspaceId/folders" `
            -Token $Token -SkillName $SkillName
    )
    $ParentId = $null
    $Action = 'reused'
    $Current = $null
    foreach ($Segment in $Segments) {
        $FolderMatches = @(
            $Folders | Where-Object {
                $_.displayName -ceq $Segment -and (
                    (
                        [string]::IsNullOrWhiteSpace($ParentId) -and
                        [string]::IsNullOrWhiteSpace([string]$_.parentFolderId)
                    ) -or
                    ([string]$_.parentFolderId -eq $ParentId)
                )
            }
        )
        if ($FolderMatches.Count -gt 1) {
            throw "Multiple workspace folders matched '$Segment'."
        }
        if ($FolderMatches.Count -eq 1) {
            $Current = $FolderMatches[0]
            $ParentId = [string]$Current.id
            continue
        }

        $Body = @{ displayName = $Segment }
        if (-not [string]::IsNullOrWhiteSpace($ParentId)) {
            $Body['parentFolderId'] = $ParentId
        }
        $Current = Invoke-FabricRequest -Method Post `
            -Uri "$script:FabricApi/workspaces/$WorkspaceId/folders" `
            -Token $Token -SkillName $SkillName `
            -Body ($Body | ConvertTo-Json -Compress)
        $ParentId = [string]$Current.id
        $Folders += $Current
        $Action = 'created'
    }
    return [pscustomobject]@{
        id          = [string]$Current.id
        displayName = $FolderPath.Trim()
        action      = $Action
    }
}

function Move-FabricItemToFolder {
    <#
    .SYNOPSIS
        Moves a Fabric item into the requested folder when needed.
    .OUTPUTS
        None.
    #>
    [CmdletBinding()]
    [OutputType([void])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$WorkspaceId,

        [Parameter(Mandatory = $true)]
        [string]$ItemId,

        [Parameter(Mandatory = $false)]
        [string]$CurrentFolderId,

        [Parameter(Mandatory = $false)]
        [string]$TargetFolderId,

        [Parameter(Mandatory = $true)]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [string]$SkillName
    )

    if (
        [string]::IsNullOrWhiteSpace($TargetFolderId) -or
        $CurrentFolderId -eq $TargetFolderId
    ) {
        return
    }
    $Body = @{ targetFolderId = $TargetFolderId } | ConvertTo-Json -Compress
    $null = Invoke-FabricRequest -Method Post `
        -Uri "$script:FabricApi/workspaces/$WorkspaceId/items/$ItemId/move" `
        -Token $Token -SkillName $SkillName -Body $Body
}

function Get-FabricItemDefinition {
    <#
    .SYNOPSIS
        Reads an item's persisted definition through getDefinition.
    .PARAMETER Format
        Optional definition format, for example 'ipynb' for notebooks. Format-specific
        requests send an empty JSON object body, matching the notebook API.
    .OUTPUTS
        The getDefinition result (an object with a definition property).
    #>
    [CmdletBinding()]
    [OutputType([object])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$WorkspaceId,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[A-Za-z]+$')]
        [string]$Collection,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$ItemId,

        [Parameter(Mandatory = $false)]
        [ValidatePattern('^[A-Za-z0-9]*$')]
        [string]$Format,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName
    )

    $Uri = "$script:FabricApi/workspaces/$WorkspaceId/$Collection/$ItemId/getDefinition"
    if ([string]::IsNullOrEmpty($Format)) {
        return Invoke-FabricRequest -Method Post -Uri $Uri -Token $Token `
            -SkillName $SkillName -FetchResult
    }
    return Invoke-FabricRequest -Method Post -Uri "${Uri}?format=$Format" -Token $Token `
        -SkillName $SkillName -Body '{}' -FetchResult
}

function Backup-FabricItemDefinition {
    <#
    .SYNOPSIS
        Snapshots an item's current definition to a JSON file before it is replaced.
    .DESCRIPTION
        Writes <Directory>/<Collection>-<ItemId>-<UTC timestamp>.json containing the
        workspace ID, collection, item ID, display name, format and the getDefinition
        payload. Restore-FabricItemDefinition replays the file through updateDefinition.
        Snapshots contain item source (for example notebook code); store them like source.
    .OUTPUTS
        PSCustomObject describing the snapshot, including Path.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$WorkspaceId,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[A-Za-z]+$')]
        [string]$Collection,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$ItemId,

        [Parameter(Mandatory = $false)]
        [string]$DisplayName,

        [Parameter(Mandatory = $false)]
        [ValidatePattern('^[A-Za-z0-9]*$')]
        [string]$Format,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Directory,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName
    )

    Assert-FabricGuid -Name 'WorkspaceId' -Value $WorkspaceId
    Assert-FabricGuid -Name 'ItemId' -Value $ItemId
    $Current = Get-FabricItemDefinition -WorkspaceId $WorkspaceId -Collection $Collection `
        -ItemId $ItemId -Format $Format -Token $Token -SkillName $SkillName
    if ($null -eq $Current -or $null -eq $Current.definition -or -not $Current.definition.parts) {
        throw "Fabric returned no definition for $Collection item $ItemId; refusing to update it without a backup."
    }

    $null = New-Item -ItemType Directory -Path $Directory -Force
    $CapturedAt = [DateTime]::UtcNow
    $FileName = "$Collection-$($ItemId.ToLowerInvariant())-$($CapturedAt.ToString('yyyyMMddTHHmmssfffZ')).json"
    $Path = Join-Path $Directory $FileName
    [ordered]@{
        schemaVersion = $script:DefinitionSnapshotSchemaVersion
        workspaceId   = $WorkspaceId
        collection    = $Collection
        itemId        = $ItemId
        displayName   = $DisplayName
        format        = $Format
        capturedAtUtc = $CapturedAt.ToString('o')
        definition    = $Current.definition
    } | ConvertTo-Json -Depth 100 | Set-Content -LiteralPath $Path -Encoding utf8NoBOM
    return [pscustomobject]@{
        WorkspaceId = $WorkspaceId
        Collection  = $Collection
        ItemId      = $ItemId
        DisplayName = $DisplayName
        Path        = (Resolve-Path -LiteralPath $Path).Path
    }
}

function Restore-FabricItemDefinition {
    <#
    .SYNOPSIS
        Restores an item definition snapshot written by Backup-FabricItemDefinition.
    .DESCRIPTION
        Posts the snapshot definition to updateDefinition. Metadata (.platform) is restored
        with updateMetadata=true when the snapshot contains a .platform part. Items created by
        a failed deployment are not deleted.
    .OUTPUTS
        PSCustomObject restore result.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateScript({ Test-Path -LiteralPath $_ -PathType Leaf })]
        [string]$Path,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName
    )

    $Snapshot = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
    if ([int]$Snapshot.schemaVersion -ne $script:DefinitionSnapshotSchemaVersion) {
        throw "Unsupported definition snapshot schemaVersion in ${Path}: $($Snapshot.schemaVersion)"
    }
    Assert-FabricGuid -Name 'Snapshot workspaceId' -Value ([string]$Snapshot.workspaceId)
    Assert-FabricGuid -Name 'Snapshot itemId' -Value ([string]$Snapshot.itemId)
    if ([string]$Snapshot.collection -notmatch $script:CollectionPattern) {
        throw "Snapshot collection is invalid in ${Path}: $($Snapshot.collection)"
    }
    if ($null -eq $Snapshot.definition -or -not $Snapshot.definition.parts) {
        throw "Snapshot $Path has no definition parts."
    }

    $UpdateUri = (
        "$script:FabricApi/workspaces/$($Snapshot.workspaceId)/$($Snapshot.collection)/" +
        "$($Snapshot.itemId)/updateDefinition"
    )
    if (@($Snapshot.definition.parts.path) -contains '.platform') {
        $UpdateUri += '?updateMetadata=true'
    }
    $Body = @{ definition = $Snapshot.definition } | ConvertTo-Json -Depth 100 -Compress
    $null = Invoke-FabricRequest -Method Post -Uri $UpdateUri -Token $Token `
        -SkillName $SkillName -Body $Body
    return [pscustomobject]@{
        WorkspaceId = [string]$Snapshot.workspaceId
        Collection  = [string]$Snapshot.collection
        ItemId      = [string]$Snapshot.itemId
        DisplayName = [string]$Snapshot.displayName
        Path        = $Path
        Action      = 'restored'
    }
}

function Set-FabricItemDefinition {
    <#
    .SYNOPSIS
        Creates a Fabric item from a definition envelope or updates the existing item.
    .PARAMETER Payload
        Create-item envelope with displayName and definition (and optionally type/description).
    .PARAMETER ExistingItem
        Pre-resolved existing item, or null when known to be absent. When omitted, the
        collection is listed and exactly one case-sensitive displayName match is required.
    .PARAMETER ConflictBehavior
        Fail, Skip, or Update (default) when the item already exists.
    .PARAMETER UpdateMetadata
        Adds updateMetadata=true to updateDefinition so .platform metadata is applied.
    .PARAMETER CreateThroughItemsEndpoint
        Creates through /items (payload must declare type) instead of /<Collection>.
    .PARAMETER BackupDirectory
        Snapshots the existing definition with Backup-FabricItemDefinition before updating.
        If updateDefinition then fails, the snapshot is restored before the error is rethrown.
    .PARAMETER DefinitionFormat
        Format passed to getDefinition for the backup, for example 'ipynb'.
    .OUTPUTS
        PSCustomObject with id, displayName, action (created, updated, skipped) and backup.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$WorkspaceId,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[A-Za-z]+$')]
        [string]$Collection,

        [Parameter(Mandatory = $true)]
        [ValidateNotNull()]
        [object]$Payload,

        [Parameter(Mandatory = $false)]
        [string]$DisplayName,

        [Parameter(Mandatory = $false)]
        [AllowNull()]
        [object]$ExistingItem,

        [Parameter(Mandatory = $false)]
        [string]$FolderId,

        [Parameter(Mandatory = $false)]
        [ValidateSet('Fail', 'Skip', 'Update')]
        [string]$ConflictBehavior = 'Update',

        [Parameter(Mandatory = $false)]
        [switch]$UpdateMetadata,

        [Parameter(Mandatory = $false)]
        [switch]$CreateThroughItemsEndpoint,

        [Parameter(Mandatory = $false)]
        [string]$BackupDirectory,

        [Parameter(Mandatory = $false)]
        [ValidatePattern('^[A-Za-z0-9]*$')]
        [string]$DefinitionFormat,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName
    )

    if ([string]::IsNullOrWhiteSpace($DisplayName)) {
        $DisplayName = [string]$Payload.displayName
    }
    if ([string]::IsNullOrWhiteSpace($DisplayName)) {
        throw "The $Collection definition envelope has no displayName."
    }
    if ($null -eq $Payload.definition -or -not $Payload.definition.parts) {
        throw "The $Collection definition envelope '$DisplayName' has no definition parts."
    }

    $CollectionUri = "$script:FabricApi/workspaces/$WorkspaceId/$Collection"
    if (-not $PSBoundParameters.ContainsKey('ExistingItem')) {
        $ItemMatches = @(
            Get-FabricCollection -Uri $CollectionUri -Token $Token -SkillName $SkillName |
                Where-Object { $_.displayName -ceq $DisplayName }
        )
        if ($ItemMatches.Count -gt 1) {
            throw "Multiple $Collection items matched exact displayName '$DisplayName'."
        }
        $ExistingItem = if ($ItemMatches.Count -eq 1) { $ItemMatches[0] } else { $null }
    }

    if ($null -ne $ExistingItem) {
        $ItemId = [string]$ExistingItem.id
        if ($ConflictBehavior -eq 'Fail') {
            throw "$Collection item '$DisplayName' already exists and ConflictBehavior is Fail."
        }
        if ($ConflictBehavior -eq 'Skip') {
            return [pscustomobject]@{
                id          = $ItemId
                displayName = $DisplayName
                action      = 'skipped'
                backup      = $null
            }
        }
        Move-FabricItemToFolder -WorkspaceId $WorkspaceId -ItemId $ItemId `
            -CurrentFolderId ([string]$ExistingItem.folderId) -TargetFolderId $FolderId `
            -Token $Token -SkillName $SkillName
        $Backup = $null
        if (-not [string]::IsNullOrWhiteSpace($BackupDirectory)) {
            $Backup = Backup-FabricItemDefinition -WorkspaceId $WorkspaceId `
                -Collection $Collection -ItemId $ItemId -DisplayName $DisplayName `
                -Format $DefinitionFormat -Directory $BackupDirectory `
                -Token $Token -SkillName $SkillName
        }
        $UpdateUri = "$CollectionUri/$ItemId/updateDefinition"
        if ($UpdateMetadata) {
            $UpdateUri += '?updateMetadata=true'
        }
        $UpdateBody = @{ definition = $Payload.definition } |
            ConvertTo-Json -Depth 100 -Compress
        try {
            $null = Invoke-FabricRequest -Method Post -Uri $UpdateUri `
                -Token $Token -SkillName $SkillName -Body $UpdateBody
        }
        catch {
            if ($null -eq $Backup) {
                throw
            }
            $UpdateError = $_.Exception.Message
            try {
                $null = Restore-FabricItemDefinition -Path $Backup.Path `
                    -Token $Token -SkillName $SkillName
            }
            catch {
                throw "$UpdateError Restoring $Collection item '$DisplayName' from $($Backup.Path) also failed: $($_.Exception.Message)"
            }
            throw "$UpdateError Restored $Collection item '$DisplayName' from $($Backup.Path)."
        }
        return [pscustomobject]@{
            id          = $ItemId
            displayName = $DisplayName
            action      = 'updated'
            backup      = $Backup
        }
    }

    $CreatePayload = $Payload | ConvertTo-Json -Depth 100 -Compress | ConvertFrom-Json
    if (-not [string]::IsNullOrWhiteSpace($FolderId)) {
        $CreatePayload | Add-Member -NotePropertyName folderId -NotePropertyValue $FolderId -Force
    }
    $CreateUri = if ($CreateThroughItemsEndpoint) {
        "$script:FabricApi/workspaces/$WorkspaceId/items"
    }
    else {
        $CollectionUri
    }
    $Created = Invoke-FabricRequest -Method Post -Uri $CreateUri `
        -Token $Token -SkillName $SkillName `
        -Body ($CreatePayload | ConvertTo-Json -Depth 100 -Compress)
    $Resolved = Resolve-FabricCreatedItem -Created $Created -CollectionUri $CollectionUri `
        -Collection $Collection -DisplayName $DisplayName -Token $Token -SkillName $SkillName
    return [pscustomobject]@{
        id          = $Resolved.id
        displayName = $Resolved.displayName
        action      = 'created'
        backup      = $null
    }
}

function Publish-FabricDefinedItem {
    <#
    .SYNOPSIS
        Creates a Fabric item from a definition payload file or updates an existing item.
    .OUTPUTS
        Deployment result metadata.
    #>
    [CmdletBinding()]
    [OutputType([pscustomobject])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$WorkspaceId,

        [Parameter(Mandatory = $true)]
        [ValidateSet('notebooks', 'semanticModels', 'reports')]
        [string]$Collection,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$DisplayName,

        [Parameter(Mandatory = $true)]
        [ValidateScript({ Test-Path -LiteralPath $_ -PathType Leaf })]
        [string]$PayloadPath,

        [Parameter(Mandatory = $false)]
        [string]$FolderId,

        [Parameter(Mandatory = $false)]
        [switch]$AllowOverwrite,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName
    )

    $Payload = Get-Content -LiteralPath $PayloadPath -Raw | ConvertFrom-Json
    $HasPlatform = @($Payload.definition.parts.path) -contains '.platform'
    $Result = Set-FabricItemDefinition -WorkspaceId $WorkspaceId -Collection $Collection `
        -Payload $Payload -DisplayName $DisplayName -FolderId $FolderId `
        -ConflictBehavior $(if ($AllowOverwrite) { 'Update' } else { 'Fail' }) `
        -UpdateMetadata:$HasPlatform -Token $Token -SkillName $SkillName
    return [pscustomobject]@{
        id          = $Result.id
        displayName = $Result.displayName
        action      = $Result.action
    }
}

Export-ModuleMember -Function @(
    'Assert-FabricGuid'
    'Backup-FabricItemDefinition'
    'Get-FabricCollection'
    'Get-FabricItemDefinition'
    'Move-FabricItemToFolder'
    'Publish-FabricDefinedItem'
    'Resolve-FabricItem'
    'Resolve-FabricWorkspace'
    'Resolve-OrCreateFabricFolderPath'
    'Restore-FabricItemDefinition'
    'Set-FabricItemDefinition'
    'Test-FabricGuid'
)
