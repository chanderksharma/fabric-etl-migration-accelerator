# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT

# Pester tests for Deploy-FabricArtifacts.ps1 deployment and -BackupBeforeUpdate rollback.
# The script is dot-sourced (its main block is skipped) and runs through the real
# FabricDeployment/FabricApi modules against a global Invoke-WebRequest mock.
# Compatible with Pester 3.4 and 5.x (see FabricApi.Tests.ps1 for the conventions).

Describe 'Deploy-FabricArtifacts deployment and rollback' {
    BeforeAll {
        $env:FABRIC_WORKSPACE_ID = ''
        $env:FABRIC_SKILL_TELEMETRY_OVERRIDE = ''
        . (Join-Path $PSScriptRoot '..\..\scripts\Deploy-FabricArtifacts.ps1')
        $global:PesterWs = '11111111-1111-4111-8111-111111111111'
        $global:PesterFlowId = '22222222-2222-4222-8222-222222222222'
        $global:PesterNbId = '44444444-4444-4444-8444-444444444444'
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
                    Method = [string]$Method; Uri = [string]$Uri; Body = $Parsed
                })
            $Response = & $global:PesterFabricRoute ([string]$Method) ([string]$Uri) $Parsed
            if ($null -eq $Response) { throw "Unexpected Fabric request: $Method $Uri" }
            if ($OutFile) { [IO.File]::WriteAllBytes($OutFile, [byte[]]$Response.Bytes) }
            $Content = if ($null -eq $Response.Body) { '' } else {
                $Response.Body | ConvertTo-Json -Depth 50 -Compress
            }
            $Status = if ($Response.Status) { $Response.Status } else { 200 }
            [pscustomobject]@{ StatusCode = $Status; Headers = @{}; Content = $Content }
        }
        function global:New-PesterParts {
            param([string[]]$Paths, [string]$Payload)
            @(foreach ($Path in $Paths) { @{ path = $Path; payload = $Payload; payloadType = 'InlineBase64' } })
        }
        function global:New-PesterCandidate {
            param([string]$Target, [string]$DisplayName, [string[]]$Parts, [bool]$RuntimeReady)
            [pscustomobject]@{
                Target               = $Target
                DisplayName          = $DisplayName
                RelativeDirectory    = 'alteryx-workflows/sample'
                RequestPath          = 'synthetic'
                Payload              = [pscustomobject]@{
                    type        = $Target
                    displayName = $DisplayName
                    definition  = [pscustomobject]@{
                        parts = @(foreach ($Path in $Parts) {
                                [pscustomobject]@{ path = $Path; payload = 'bmV3'; payloadType = 'InlineBase64' }
                            })
                    }
                }
                ExpectedParts        = $Parts
                RuntimeReady         = $RuntimeReady
                ValidationQueryNames = @('Orders')
                RequiredBindings     = @()
            }
        }
    }

    AfterAll {
        Remove-Module FabricDeployment, FabricApi -Force -ErrorAction SilentlyContinue
        foreach ($Name in @(
                'Assert-PesterFabric', 'Get-PesterFabricError', 'Start-Sleep', 'Invoke-WebRequest',
                'New-PesterParts', 'New-PesterCandidate'
            )) {
            Remove-Item -LiteralPath "Function:\$Name" -ErrorAction SilentlyContinue
        }
    }

    BeforeEach {
        $global:PesterFabricRequests = [Collections.Generic.List[object]]::new()
        $global:PesterNotebookReads = 0
        $global:PesterFabricRoute = {
            param($Method, $Uri)
            $DataflowParts = @('mashup.pq', 'queryMetadata.json', '.platform')
            if ($Method -eq 'Get' -and $Uri -eq "$global:PesterApi/dataflows") {
                return @{ Body = @{ value = @(@{ id = $global:PesterFlowId; displayName = 'Flow' }) } }
            }
            if ($Method -eq 'Get' -and $Uri -eq "$global:PesterApi/notebooks") {
                return @{ Body = @{ value = @(@{ id = $global:PesterNbId; displayName = 'Nb' }) } }
            }
            if ($Uri -eq "$global:PesterApi/dataflows/$global:PesterFlowId/getDefinition") {
                return @{ Body = @{ definition = @{ parts = (New-PesterParts $DataflowParts 'b2xk') } } }
            }
            if ($Uri -eq "$global:PesterApi/notebooks/$global:PesterNbId/getDefinition?format=ipynb") {
                $global:PesterNotebookReads++
                # The second read is the post-update readback; it is missing .platform.
                $Parts = if ($global:PesterNotebookReads -eq 1) {
                    @('notebook-content.ipynb', '.platform')
                }
                else {
                    @('notebook-content.ipynb')
                }
                return @{ Body = @{ definition = @{ format = 'ipynb'; parts = (New-PesterParts $Parts 'b2xk') } } }
            }
            if ($Uri -like '*/updateDefinition*') { return @{ Body = $null } }
            if ($Uri -like '*/executeQuery') {
                if ($global:PesterQueryFails) { return @{ Status = 400; Bytes = [Text.Encoding]::UTF8.GetBytes('{"errorCode":"QueryFailed"}') } }
                return @{ Bytes = [byte[]](255, 255, 255, 255, 0, 1) }
            }
        }
        $global:PesterQueryFails = $false
    }

    It 'restores every updated definition, newest first, when a later step fails' {
        $BackupDir = Join-Path $TestDrive 'snapshots'
        $Candidates = @(
            (New-PesterCandidate -Target Dataflow -DisplayName 'Flow' `
                -Parts @('mashup.pq', 'queryMetadata.json', '.platform') -RuntimeReady $true)
            (New-PesterCandidate -Target Notebook -DisplayName 'Nb' `
                -Parts @('notebook-content.ipynb', '.platform') -RuntimeReady $true)
        )
        $Message = Get-PesterFabricError {
            $null = Invoke-FabricDeployment -Workspace $global:PesterWs -Candidates $Candidates `
                -OnConflict Update -Token 'pester-token' -BackupDirectory $BackupDir 3>$null
        }
        Assert-PesterFabric ($Message -like "*readback is missing: .platform*Rolled back 2 of 2 updated definition(s).") $Message
        $Updates = @($global:PesterFabricRequests | Where-Object { $_.Uri -like '*/updateDefinition*' })
        Assert-PesterFabric ($Updates.Count -eq 4) "two updates and two restores, got $($Updates.Count)"
        Assert-PesterFabric ($Updates[0].Uri -like "*/dataflows/$global:PesterFlowId/updateDefinition?updateMetadata=true") 'dataflow update'
        Assert-PesterFabric ($Updates[1].Uri -like "*/notebooks/$global:PesterNbId/updateDefinition") 'notebook update'
        Assert-PesterFabric ($Updates[2].Uri -like "*/notebooks/$global:PesterNbId/updateDefinition?updateMetadata=true") 'notebook restored first'
        Assert-PesterFabric ($Updates[3].Uri -like "*/dataflows/$global:PesterFlowId/updateDefinition?updateMetadata=true") 'dataflow restored last'
        Assert-PesterFabric ($Updates[2].Body.definition.parts[0].payload -eq 'b2xk') 'old notebook payload restored'
        Assert-PesterFabric (@(Get-ChildItem -LiteralPath $BackupDir -Filter '*.json').Count -eq 2) 'two snapshots'
        $Queries = @($global:PesterFabricRequests | Where-Object { $_.Uri -like '*/executeQuery' })
        Assert-PesterFabric ($Queries.Count -eq 1) 'saved query validated through the shared transport'
    }

    It 'reports executeQuery failures from the shared transport without a rollback when no backup was requested' {
        $global:PesterQueryFails = $true
        $Candidates = @(
            (New-PesterCandidate -Target Dataflow -DisplayName 'Flow' `
                -Parts @('mashup.pq', 'queryMetadata.json', '.platform') -RuntimeReady $true)
        )
        $Message = Get-PesterFabricError {
            $null = Invoke-FabricDeployment -Workspace $global:PesterWs -Candidates $Candidates `
                -OnConflict Update -Token 'pester-token' 3>$null
        }
        Assert-PesterFabric ($Message -like "executeQuery failed for 'Orders': Fabric request failed (400): *QueryFailed*") $Message
        Assert-PesterFabric ($Message -notlike '*Rolled back*') $Message
        $Updates = @($global:PesterFabricRequests | Where-Object { $_.Uri -like '*/updateDefinition*' })
        Assert-PesterFabric ($Updates.Count -eq 1) 'no restore without a backup'
    }
}
