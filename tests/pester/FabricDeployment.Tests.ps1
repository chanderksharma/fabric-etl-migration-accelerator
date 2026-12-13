# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT

# Pester tests for the FabricDeployment.psm1 resource layer. The real FabricApi transport runs
# against a global Invoke-WebRequest mock that routes requests to $global:PesterFabricRoute.
# Compatible with Pester 3.4 and 5.x (see FabricApi.Tests.ps1 for the conventions).

Describe 'FabricDeployment resource layer' {
    BeforeAll {
        Import-Module (Join-Path $PSScriptRoot '..\..\scripts\FabricDeployment.psm1') -Force
        $env:FABRIC_SKILL_TELEMETRY_OVERRIDE = ''
        $global:PesterWs = '11111111-1111-4111-8111-111111111111'
        $global:PesterItem = '22222222-2222-4222-8222-222222222222'
        $global:PesterFolder = '33333333-3333-4333-8333-333333333333'
        $global:PesterApi = "https://api.fabric.microsoft.com/v1/workspaces/$global:PesterWs"

        function global:Assert-PesterFabric {
            param([bool]$Condition, [string]$Message)
            if (-not $Condition) { throw "Assertion failed: $Message" }
        }
        function global:Get-PesterFabricError {
            param([scriptblock]$Action)
            try { & $Action } catch { return $_.Exception.Message }
            throw 'Expected an error, but the command succeeded.'
        }
        function global:Initialize-PesterFabricRoute {
            param([scriptblock]$Route)
            $global:PesterFabricRoute = $Route
            $global:PesterFabricRequests = [Collections.Generic.List[object]]::new()
        }
        function global:Get-PesterFabricRequests {
            param([string]$Method, [string]$Like = '*')
            @($global:PesterFabricRequests | Where-Object { $_.Method -eq $Method -and $_.Uri -like $Like })
        }
        function global:Start-Sleep {
            param([int]$Seconds, [int]$Milliseconds)
        }
        function global:Invoke-WebRequest {
            param(
                $Method, $Uri, $Headers, $Body, $Form, $OutFile, $MaximumRedirection, $TimeoutSec,
                [switch]$SkipHttpErrorCheck, [switch]$PassThru
            )
            $Parsed = if ($Body) { $Body | ConvertFrom-Json } else { $null }
            $global:PesterFabricRequests.Add([pscustomobject]@{
                    Method = [string]$Method
                    Uri    = [string]$Uri
                    Body   = $Parsed
                })
            $Response = & $global:PesterFabricRoute ([string]$Method) ([string]$Uri) $Parsed
            if ($null -eq $Response) { throw "Unexpected Fabric request: $Method $Uri" }
            $Content = if ($null -eq $Response.Body) { '' } else {
                $Response.Body | ConvertTo-Json -Depth 50 -Compress
            }
            $Status = if ($Response.Status) { $Response.Status } else { 200 }
            [pscustomobject]@{ StatusCode = $Status; Headers = @{}; Content = $Content }
        }
        function global:New-PesterDefinition {
            param([string[]]$Paths)
            [pscustomobject]@{
                parts = @(
                    foreach ($Path in $Paths) {
                        [pscustomobject]@{ path = $Path; payload = 'e30='; payloadType = 'InlineBase64' }
                    }
                )
            }
        }
    }

    AfterAll {
        Remove-Module FabricDeployment, FabricApi -Force -ErrorAction SilentlyContinue
        foreach ($Name in @(
                'Assert-PesterFabric', 'Get-PesterFabricError', 'Initialize-PesterFabricRoute',
                'Get-PesterFabricRequests', 'Start-Sleep', 'Invoke-WebRequest', 'New-PesterDefinition'
            )) {
            Remove-Item -LiteralPath "Function:\$Name" -ErrorAction SilentlyContinue
        }
    }

    Context 'Assert-FabricGuid' {
        It 'accepts canonical GUIDs and rejects empty, braced or padded values' {
            Assert-FabricGuid -Name 'Id' -Value $global:PesterWs
            Assert-PesterFabric (Test-FabricGuid -Value '00000000-0000-0000-0000-000000000001') 'version-agnostic'
            foreach ($Bad in @(
                    '', '00000000-0000-0000-0000-000000000000', "{$global:PesterWs}",
                    "$global:PesterWs`n", 'not-a-guid'
                )) {
                Assert-PesterFabric (-not (Test-FabricGuid -Value $Bad)) "rejects '$Bad'"
            }
            $Message = Get-PesterFabricError { Assert-FabricGuid -Name 'WorkspaceId' -Value 'x' }
            Assert-PesterFabric ($Message -eq 'WorkspaceId must be a non-empty GUID: x') $Message
        }
    }

    Context 'Get-FabricCollection' {
        It 'follows same-collection continuation pages' {
            Initialize-PesterFabricRoute {
                param($Method, $Uri)
                if ($Uri -eq "$global:PesterApi/items") {
                    return @{ Body = @{ value = @(@{ id = 'a'; displayName = 'A' })
                            continuationUri = "$global:PesterApi/items?continuationToken=abc" } }
                }
                if ($Uri -eq "$global:PesterApi/items?continuationToken=abc") {
                    return @{ Body = @{ value = @(@{ id = 'b'; displayName = 'B' }) } }
                }
            }
            $Items = @(Get-FabricCollection -Uri "$global:PesterApi/items" -Token 'pester-token' -SkillName 'pester')
            Assert-PesterFabric (($Items.id -join ',') -eq 'a,b') 'two pages read'
        }

        It 'rejects a continuation URI outside the collection' {
            Initialize-PesterFabricRoute {
                param($Method, $Uri)
                @{ Body = @{ value = @(); continuationUri = 'https://evil.example/v1/items?x=1' } }
            }
            $Message = Get-PesterFabricError {
                Get-FabricCollection -Uri "$global:PesterApi/items" -Token 'pester-token' -SkillName 'pester' `
                    -ResourceLabel 'provisioning'
            }
            Assert-PesterFabric ($Message -eq 'Fabric returned an invalid or repeated provisioning page URI') $Message
            Assert-PesterFabric ($global:PesterFabricRequests.Count -eq 1) 'foreign page not requested'
        }

        It 'rejects a repeated continuation URI' {
            Initialize-PesterFabricRoute {
                param($Method, $Uri)
                @{ Body = @{ value = @(); continuationUri = "$global:PesterApi/items" } }
            }
            $Message = Get-PesterFabricError {
                Get-FabricCollection -Uri "$global:PesterApi/items" -Token 'pester-token' -SkillName 'pester'
            }
            Assert-PesterFabric ($Message -like '*invalid or repeated page URI') $Message
        }

        It 'rejects a page without a value array and entries without display names' {
            Initialize-PesterFabricRoute { param($Method, $Uri) @{ Body = @{ value = 'oops' } } }
            $Message = Get-PesterFabricError {
                Get-FabricCollection -Uri "$global:PesterApi/items" -Token 'pester-token' -SkillName 'pester' `
                    -ResourceLabel 'stage-items'
            }
            Assert-PesterFabric ($Message -eq 'Fabric returned an invalid stage-items collection') $Message

            Initialize-PesterFabricRoute { param($Method, $Uri) @{ Body = @{ value = @(@{ id = 'a' }) } } }
            $Message = Get-PesterFabricError {
                Get-FabricCollection -Uri "$global:PesterApi/items" -Token 'pester-token' -SkillName 'pester' `
                    -RequireDisplayName
            }
            Assert-PesterFabric ($Message -eq 'Fabric returned a collection entry without a display name') $Message
        }
    }

    Context 'Resolve-FabricWorkspace' {
        It 'creates a missing workspace only with CreateIfMissing and a capacity' {
            Initialize-PesterFabricRoute {
                param($Method, $Uri, $Body)
                if ($Method -eq 'Get') { return @{ Body = @{ value = @() } } }
                @{ Status = 201; Body = @{ id = $global:PesterWs; displayName = $Body.displayName } }
            }
            $Message = Get-PesterFabricError {
                Resolve-FabricWorkspace -WorkspaceName 'New WS' -Token 'pester-token' -SkillName 'pester'
            }
            Assert-PesterFabric ($Message -like "Workspace 'New WS' was not found.*") $Message
            $Message = Get-PesterFabricError {
                Resolve-FabricWorkspace -WorkspaceName 'New WS' -CreateIfMissing -Token 'pester-token' -SkillName 'pester'
            }
            Assert-PesterFabric ($Message -like '*valid -CapacityId GUID*') $Message

            $Workspace = Resolve-FabricWorkspace -WorkspaceName 'New WS' -CreateIfMissing `
                -CapacityId $global:PesterFolder -Token 'pester-token' -SkillName 'pester'
            Assert-PesterFabric ($Workspace.id -eq $global:PesterWs) 'created workspace id'
            $Create = Get-PesterFabricRequests -Method 'Post'
            Assert-PesterFabric ($Create.Count -eq 1 -and $Create[0].Body.capacityId -eq $global:PesterFolder) 'one create'
        }
    }

    Context 'Resolve-FabricItem -CreateIfMissing' {
        It 'reuses an exact match and moves it into the target folder' {
            Initialize-PesterFabricRoute {
                param($Method, $Uri)
                if ($Method -eq 'Get') {
                    return @{ Body = @{ value = @(
                                @{ id = $global:PesterItem; displayName = 'Lake'; folderId = $null }
                                @{ id = 'other'; displayName = 'lake' }
                            ) } }
                }
                if ($Uri -like '*/move') { return @{ Body = $null } }
            }
            $Item = Resolve-FabricItem -WorkspaceId $global:PesterWs -Collection 'lakehouses' `
                -DisplayName 'Lake' -CreateIfMissing -FolderId $global:PesterFolder `
                -Token 'pester-token' -SkillName 'pester'
            Assert-PesterFabric ($Item.action -eq 'reused' -and $Item.id -eq $global:PesterItem) 'reused'
            $Moves = Get-PesterFabricRequests -Method 'Post' -Like '*/move'
            Assert-PesterFabric ($Moves.Count -eq 1 -and $Moves[0].Body.targetFolderId -eq $global:PesterFolder) 'moved'
        }

        It 'creates a missing item in the folder with its description' {
            Initialize-PesterFabricRoute {
                param($Method, $Uri, $Body)
                if ($Method -eq 'Get') { return @{ Body = @{ value = @() } } }
                @{ Status = 201; Body = @{ id = $global:PesterItem; displayName = $Body.displayName } }
            }
            $Item = Resolve-FabricItem -WorkspaceId $global:PesterWs -Collection 'environments' `
                -DisplayName 'Env' -Description 'Runtime' -CreateIfMissing -FolderId $global:PesterFolder `
                -Token 'pester-token' -SkillName 'pester'
            Assert-PesterFabric ($Item.action -eq 'created') 'created'
            $Create = (Get-PesterFabricRequests -Method 'Post' -Like '*/environments')[0]
            Assert-PesterFabric ($Create.Body.folderId -eq $global:PesterFolder -and
                $Create.Body.description -eq 'Runtime') 'create body'
        }
    }

    Context 'Set-FabricItemDefinition' {
        It 'creates through the items endpoint and resolves an LRO-created item by name' {
            Initialize-PesterFabricRoute {
                param($Method, $Uri)
                if ($Method -eq 'Post' -and $Uri -eq "$global:PesterApi/items") {
                    return @{ Status = 200; Body = @{ status = 'Succeeded' } }
                }
                if ($Method -eq 'Get') {
                    return @{ Body = @{ value = @(@{ id = $global:PesterItem; displayName = 'Flow' }) } }
                }
            }
            $Payload = [pscustomobject]@{
                displayName = 'Flow'; type = 'Dataflow'; definition = (New-PesterDefinition 'mashup.pq')
            }
            $Result = Set-FabricItemDefinition -WorkspaceId $global:PesterWs -Collection 'dataflows' `
                -Payload $Payload -ExistingItem $null -CreateThroughItemsEndpoint `
                -FolderId $global:PesterFolder -Token 'pester-token' -SkillName 'pester'
            Assert-PesterFabric ($Result.action -eq 'created' -and $Result.id -eq $global:PesterItem) 'created'
            $Create = (Get-PesterFabricRequests -Method 'Post')[0]
            Assert-PesterFabric ($Create.Body.folderId -eq $global:PesterFolder -and $Create.Body.type -eq 'Dataflow') 'body'
            Assert-PesterFabric ($null -eq $Payload.folderId) 'caller payload not mutated'
        }

        It 'honours Fail and Skip conflict behaviours without writing' {
            Initialize-PesterFabricRoute { param($Method, $Uri) $null }
            $Existing = [pscustomobject]@{ id = $global:PesterItem; displayName = 'Nb' }
            $Payload = [pscustomobject]@{ displayName = 'Nb'; definition = (New-PesterDefinition 'a') }
            $Message = Get-PesterFabricError {
                Set-FabricItemDefinition -WorkspaceId $global:PesterWs -Collection 'notebooks' `
                    -Payload $Payload -ExistingItem $Existing -ConflictBehavior Fail -Token 'pester-token' -SkillName 'pester'
            }
            Assert-PesterFabric ($Message -like "*'Nb' already exists*") $Message
            $Skipped = Set-FabricItemDefinition -WorkspaceId $global:PesterWs -Collection 'notebooks' `
                -Payload $Payload -ExistingItem $Existing -ConflictBehavior Skip -Token 'pester-token' -SkillName 'pester'
            Assert-PesterFabric ($Skipped.action -eq 'skipped') 'skipped'
            Assert-PesterFabric ($global:PesterFabricRequests.Count -eq 0) 'no requests'
        }

        It 'backs up the current definition before updating with metadata' {
            $BackupDir = Join-Path $TestDrive 'backups-update'
            Initialize-PesterFabricRoute {
                param($Method, $Uri)
                if ($Method -eq 'Get') {
                    return @{ Body = @{ value = @(@{ id = $global:PesterItem; displayName = 'Nb' }) } }
                }
                if ($Uri -like '*/getDefinition?format=ipynb') {
                    return @{ Body = @{ definition = @{ format = 'ipynb'; parts = @(
                                    @{ path = 'notebook-content.ipynb'; payload = 'b2xk'; payloadType = 'InlineBase64' }
                                    @{ path = '.platform'; payload = 'e30='; payloadType = 'InlineBase64' }
                                ) } } }
                }
                if ($Uri -like '*/updateDefinition*') { return @{ Body = $null } }
            }
            $Payload = [pscustomobject]@{
                displayName = 'Nb'; definition = (New-PesterDefinition 'notebook-content.ipynb', '.platform')
            }
            $Result = Set-FabricItemDefinition -WorkspaceId $global:PesterWs -Collection 'notebooks' `
                -Payload $Payload -UpdateMetadata -BackupDirectory $BackupDir -DefinitionFormat 'ipynb' `
                -Token 'pester-token' -SkillName 'pester'
            Assert-PesterFabric ($Result.action -eq 'updated') 'updated'
            $Update = Get-PesterFabricRequests -Method 'Post' -Like '*/updateDefinition*'
            Assert-PesterFabric ($Update.Count -eq 1 -and $Update[0].Uri -like '*?updateMetadata=true') 'metadata update'
            $Snapshot = Get-Content -LiteralPath $Result.backup.Path -Raw | ConvertFrom-Json
            Assert-PesterFabric ($Snapshot.itemId -eq $global:PesterItem -and $Snapshot.collection -eq 'notebooks') 'snapshot ids'
            Assert-PesterFabric ($Snapshot.definition.parts[0].payload -eq 'b2xk') 'snapshot payload'
        }

        It 'restores the snapshot when updateDefinition fails' {
            $BackupDir = Join-Path $TestDrive 'backups-failure'
            $global:PesterUpdateCount = 0
            Initialize-PesterFabricRoute {
                param($Method, $Uri, $Body)
                if ($Uri -like '*/getDefinition') {
                    return @{ Body = @{ definition = @{ parts = @(@{ path = 'mashup.pq'; payload = 'b2xk' }) } } }
                }
                if ($Uri -like '*/updateDefinition*') {
                    $global:PesterUpdateCount++
                    if ($global:PesterUpdateCount -eq 1) { return @{ Status = 400; Body = @{ errorCode = 'InvalidDefinition' } } }
                    return @{ Body = $null }
                }
            }
            $Existing = [pscustomobject]@{ id = $global:PesterItem; displayName = 'Flow' }
            $Payload = [pscustomobject]@{ displayName = 'Flow'; definition = (New-PesterDefinition 'mashup.pq') }
            $Message = Get-PesterFabricError {
                Set-FabricItemDefinition -WorkspaceId $global:PesterWs -Collection 'dataflows' `
                    -Payload $Payload -ExistingItem $Existing -BackupDirectory $BackupDir `
                    -Token 'pester-token' -SkillName 'pester'
            }
            Assert-PesterFabric ($Message -like '*InvalidDefinition*Restored dataflows item*') $Message
            $Updates = Get-PesterFabricRequests -Method 'Post' -Like '*/updateDefinition*'
            Assert-PesterFabric ($Updates.Count -eq 2) 'update then restore'
            Assert-PesterFabric ($Updates[1].Body.definition.parts[0].payload -eq 'b2xk') 'restored old payload'
        }
    }

    Context 'Backup-FabricItemDefinition / Restore-FabricItemDefinition' {
        It 'refuses to back up an item without a definition' {
            Initialize-PesterFabricRoute { param($Method, $Uri) @{ Body = @{ definition = $null } } }
            $Message = Get-PesterFabricError {
                Backup-FabricItemDefinition -WorkspaceId $global:PesterWs -Collection 'reports' `
                    -ItemId $global:PesterItem -Directory (Join-Path $TestDrive 'none') -Token 'pester-token' -SkillName 'pester'
            }
            Assert-PesterFabric ($Message -like '*refusing to update it without a backup*') $Message
        }

        It 'rejects a tampered snapshot before calling Fabric' {
            $Path = Join-Path $TestDrive 'tampered.json'
            @{
                schemaVersion = 1; workspaceId = $global:PesterWs; collection = 'reports'
                itemId = '../../evil'; definition = @{ parts = @(@{ path = 'a' }) }
            } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $Path
            Initialize-PesterFabricRoute { param($Method, $Uri) $null }
            $Message = Get-PesterFabricError {
                Restore-FabricItemDefinition -Path $Path -Token 'pester-token' -SkillName 'pester'
            }
            Assert-PesterFabric ($Message -like 'Snapshot itemId must be a non-empty GUID*') $Message
            Assert-PesterFabric ($global:PesterFabricRequests.Count -eq 0) 'no requests'
        }
    }
}
