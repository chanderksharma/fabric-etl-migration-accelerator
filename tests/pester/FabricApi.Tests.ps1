# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT

# Pester tests for the FabricApi.psm1 transport. Compatible with Pester 3.4 and 5.x: setup
# lives in BeforeAll, assertions use Assert-PesterFabric (no Should syntax), and every HTTP
# call is served by global Invoke-WebRequest / Invoke-RestMethod / Start-Sleep mocks, which
# module code resolves before the cmdlets. Explicit mock functions are used instead of
# Pester's Mock command because Pester 3.4 does not bind cmdlet parameters in mocks on
# PowerShell 7.

Describe 'FabricApi transport' {
    BeforeAll {
        $ModulePath = Join-Path $PSScriptRoot '..\..\scripts\FabricApi.psm1'
        Import-Module $ModulePath -Force
        $env:FABRIC_SKILL_TELEMETRY_OVERRIDE = ''

        function global:Assert-PesterFabric {
            param([bool]$Condition, [string]$Message)
            if (-not $Condition) { throw "Assertion failed: $Message" }
        }
        function global:Get-PesterFabricError {
            param([scriptblock]$Action)
            try { & $Action } catch { return $_.Exception.Message }
            throw 'Expected an error, but the command succeeded.'
        }
        function global:Initialize-PesterFabricResponses {
            param([object[]]$Responses)
            $global:PesterFabricQueue = [Collections.Generic.Queue[object]]::new()
            foreach ($Response in $Responses) { $global:PesterFabricQueue.Enqueue($Response) }
            $global:PesterFabricRequests = [Collections.Generic.List[object]]::new()
            $global:PesterFabricSleeps = [Collections.Generic.List[int]]::new()
        }
        function global:New-PesterFabricResponse {
            param([int]$Status, [string]$Content = '', [hashtable]$Headers = @{}, [byte[]]$File)
            [pscustomobject]@{ Status = $Status; Content = $Content; Headers = $Headers; File = $File }
        }
        function global:Start-Sleep {
            param([int]$Seconds, [int]$Milliseconds)
            $global:PesterFabricSleeps.Add($Seconds)
        }
        function global:Invoke-WebRequest {
            param(
                $Method, $Uri, $Headers, $Body, $Form, $OutFile, $MaximumRedirection, $TimeoutSec,
                [switch]$SkipHttpErrorCheck, [switch]$PassThru
            )
            $global:PesterFabricRequests.Add([pscustomobject]@{
                    Method     = [string]$Method
                    Uri        = [string]$Uri
                    OutFile    = [string]$OutFile
                    PassThru   = [bool]$PassThru
                    TimeoutSec = $TimeoutSec
                    Headers    = $Headers
                })
            $Next = $global:PesterFabricQueue.Dequeue()
            if ($OutFile) {
                $Bytes = if ($null -ne $Next.File) { $Next.File } else {
                    [Text.Encoding]::UTF8.GetBytes($Next.Content)
                }
                [IO.File]::WriteAllBytes($OutFile, $Bytes)
            }
            $ResponseHeaders = @{}
            foreach ($Key in $Next.Headers.Keys) { $ResponseHeaders[$Key] = [string[]]@($Next.Headers[$Key]) }
            [pscustomobject]@{
                StatusCode = $Next.Status
                Headers    = $ResponseHeaders
                Content    = $Next.Content
            }
        }
        function global:Invoke-RestMethod {
            param($Method, $Uri, $Headers, $ContentType, $Body, $TimeoutSec)
            $global:PesterTokenCalls.Add($TimeoutSec)
            & $global:PesterTokenBehavior
        }
    }

    AfterAll {
        Remove-Module FabricApi -Force -ErrorAction SilentlyContinue
        foreach ($Name in @(
                'Assert-PesterFabric', 'Get-PesterFabricError',
                'Initialize-PesterFabricResponses', 'New-PesterFabricResponse',
                'Start-Sleep', 'Invoke-WebRequest', 'Invoke-RestMethod'
            )) {
            Remove-Item -LiteralPath "Function:\$Name" -ErrorAction SilentlyContinue
        }
    }

    Context 'retry policy' {
        It 'retries GET on 500, 502 and 504 and honours Retry-After' {
            Initialize-PesterFabricResponses @(
                (New-PesterFabricResponse -Status 500)
                (New-PesterFabricResponse -Status 502 -Headers @{ 'Retry-After' = '2' })
                (New-PesterFabricResponse -Status 504)
                (New-PesterFabricResponse -Status 200 -Content '{"ok":true}')
            )
            $Result = Invoke-FabricRequest -Method Get `
                -Uri 'https://api.fabric.microsoft.com/v1/workspaces' -Token 't' -SkillName 'pester'
            Assert-PesterFabric ($Result.ok -eq $true) 'GET result parsed'
            Assert-PesterFabric ($global:PesterFabricRequests.Count -eq 4) 'four GET attempts'
            Assert-PesterFabric (($global:PesterFabricSleeps -join ',') -eq '5,2,5') 'retry delays'
        }

        It 'does not retry POST on 500 to avoid duplicate creates' {
            Initialize-PesterFabricResponses @((New-PesterFabricResponse -Status 500 -Content 'boom'))
            $Message = Get-PesterFabricError {
                Invoke-FabricRequest -Method Post `
                    -Uri 'https://api.fabric.microsoft.com/v1/workspaces/w/items' `
                    -Token 't' -SkillName 'pester' -Body '{}'
            }
            Assert-PesterFabric ($Message -like '*Fabric request failed (500): boom*') $Message
            Assert-PesterFabric ($global:PesterFabricRequests.Count -eq 1) 'single POST attempt'
        }

        It 'redacts the bearer token when the error body echoes it' {
            Initialize-PesterFabricResponses @(
                (New-PesterFabricResponse -Status 401 -Content 'bad token secret-token-value')
            )
            $Message = Get-PesterFabricError {
                Invoke-FabricRequest -Method Get `
                    -Uri 'https://api.fabric.microsoft.com/v1/workspaces' `
                    -Token 'secret-token-value' -SkillName 'pester'
            }
            Assert-PesterFabric ($Message -notlike '*secret-token-value*') $Message
            Assert-PesterFabric ($Message.Contains('[REDACTED]')) $Message
        }
    }

    Context 'OutFile downloads' {
        It 'streams a successful response to the file without parsing it' {
            $Target = Join-Path $TestDrive 'download.arrow'
            Initialize-PesterFabricResponses @(
                (New-PesterFabricResponse -Status 200 -File ([byte[]](255, 255, 255, 255, 1)))
            )
            $File = Invoke-FabricRequest -Method Post `
                -Uri 'https://api.fabric.microsoft.com/v1/workspaces/w/dataflows/d/executeQuery' `
                -Token 't' -SkillName 'pester' -Body '{"QueryName":"Q"}' -OutFile $Target
            Assert-PesterFabric ($File.FullName -eq (Get-Item -LiteralPath $Target).FullName) 'returns file'
            Assert-PesterFabric ([IO.File]::ReadAllBytes($Target).Length -eq 5) 'raw bytes kept'
            $Request = $global:PesterFabricRequests[0]
            Assert-PesterFabric ($Request.PassThru -and $Request.OutFile -eq $Target) 'OutFile+PassThru'
            Assert-PesterFabric ($Request.TimeoutSec -eq 60) 'request timeout'
        }

        It 'reports the error body and removes the partial file on failure' {
            $Target = Join-Path $TestDrive 'failed.arrow'
            Initialize-PesterFabricResponses @(
                (New-PesterFabricResponse -Status 400 -Content '{"errorCode":"QueryFailed"}')
            )
            $Message = Get-PesterFabricError {
                Invoke-FabricRequest -Method Post `
                    -Uri 'https://api.fabric.microsoft.com/v1/workspaces/w/dataflows/d/executeQuery' `
                    -Token 't' -SkillName 'pester' -Body '{}' -OutFile $Target
            }
            Assert-PesterFabric ($Message.Contains('(400): {"errorCode":"QueryFailed"}')) $Message
            Assert-PesterFabric (-not (Test-Path -LiteralPath $Target)) 'partial file removed'
        }
    }

    Context 'Retry-After parsing' {
        It 'waits until a future HTTP-date and caps it at 60 seconds' {
            InModuleScope FabricApi {
                $script:UtcNowProvider = { [DateTimeOffset]::new(2026, 10, 21, 7, 27, 50, [TimeSpan]::Zero) }
                try {
                    $Near = Get-BoundedRetryDelay -RetryAfterHeader 'Wed, 21 Oct 2026 07:28:00 GMT'
                    $Far = Get-BoundedRetryDelay -RetryAfterHeader 'Wed, 21 Oct 2026 09:00:00 GMT'
                    $Past = Get-BoundedRetryDelay -RetryAfterHeader 'Wed, 21 Oct 2026 07:00:00 GMT'
                    $Invalid = Get-BoundedRetryDelay -RetryAfterHeader 'Wed, 32 Oct 2026 07:28:00 GMT'
                }
                finally {
                    $script:UtcNowProvider = { [DateTimeOffset]::UtcNow }
                }
                if ("$Near,$Far,$Past,$Invalid" -ne '10,60,5,5') {
                    throw "Unexpected HTTP-date delays: $Near,$Far,$Past,$Invalid"
                }
            }
        }
    }

    Context 'token acquisition' {
        BeforeEach {
            $env:AZURE_CLIENT_ID = 'pester-client'
            $env:AZURE_TENANT_ID = 'pester-tenant'
            $env:AZURE_CLIENT_SECRET = 'pester-secret'
            $env:AZURE_FEDERATED_TOKEN = ''
            $env:AZURE_FEDERATED_TOKEN_FILE = ''
            $global:PesterTokenCalls = [Collections.Generic.List[object]]::new()
            $global:PesterFabricSleeps = [Collections.Generic.List[int]]::new()
        }

        AfterEach {
            foreach ($Name in @('AZURE_CLIENT_ID', 'AZURE_TENANT_ID', 'AZURE_CLIENT_SECRET')) {
                Remove-Item -LiteralPath "Env:$Name" -ErrorAction SilentlyContinue
            }
        }

        It 'retries a transient token endpoint failure with a timeout' {
            $global:PesterTokenBehavior = {
                if ($global:PesterTokenCalls.Count -lt 3) {
                    throw [Microsoft.PowerShell.Commands.HttpResponseException]::new(
                        'Service Unavailable', [Net.Http.HttpResponseMessage]::new(503)
                    )
                }
                [pscustomobject]@{ access_token = 'pester-access-token' }
            }
            $Token = Get-FabricAccessToken
            Assert-PesterFabric ($Token -eq 'pester-access-token') 'token returned'
            Assert-PesterFabric ($global:PesterTokenCalls.Count -eq 3) 'three token attempts'
            Assert-PesterFabric (($global:PesterTokenCalls -join ',') -eq '30,30,30') 'token timeout'
            Assert-PesterFabric (($global:PesterFabricSleeps -join ',') -eq '2,4') 'token backoff'
        }

        It 'does not retry a non-transient token endpoint failure' {
            $global:PesterTokenBehavior = {
                throw [Microsoft.PowerShell.Commands.HttpResponseException]::new(
                    'invalid_client', [Net.Http.HttpResponseMessage]::new(401)
                )
            }
            $Message = Get-PesterFabricError { Get-FabricAccessToken }
            Assert-PesterFabric ($Message -like '*invalid_client*') $Message
            Assert-PesterFabric ($global:PesterTokenCalls.Count -eq 1) 'single token attempt'
        }

        It 'stops after the bounded number of token attempts' {
            $global:PesterTokenBehavior = {
                throw [Net.Http.HttpRequestException]::new('The operation timed out.')
            }
            $Message = Get-PesterFabricError { Get-FabricAccessToken }
            Assert-PesterFabric ($Message -like 'Microsoft Entra token request failed after 3 attempts*') $Message
            Assert-PesterFabric ($Message -notlike '*pester-secret*') 'secret not echoed'
            Assert-PesterFabric ($global:PesterTokenCalls.Count -eq 3) 'three token attempts'
        }
    }
}
