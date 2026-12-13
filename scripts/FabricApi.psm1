# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT

# FabricApi.psm1
# Purpose: Shared Microsoft Entra authentication and Fabric REST helpers.

#Requires -Version 7.0

$script:FabricApiBaseUri = 'https://api.fabric.microsoft.com/v1'
$script:FabricApiAllowedHost = 'api.fabric.microsoft.com'
$script:MaxRetryAfterSeconds = 60
$script:DefaultRetryAfterSeconds = 5
$script:DefaultRequestTimeoutSeconds = 60
$script:MaxRequestAttempts = 6
$script:MaxLroPolls = 120
$script:MaxErrorBodyLength = 1000
$script:MinRedactedTokenLength = 8
# GET is idempotent, so transient server errors are retried. Mutations are retried only on
# throttling (429) and 503, which Fabric guarantees were not applied, to avoid duplicate creates.
$script:IdempotentRetryStatusCodes = @(429, 500, 502, 503, 504)
$script:MutationRetryStatusCodes = @(429, 503)
$script:TokenRequestTimeoutSeconds = 30
$script:TokenRequestMaxAttempts = 3
$script:UtcNowProvider = { [DateTimeOffset]::UtcNow }
$script:HttpDatePattern = (
    '^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), (?<day>\d{2}) ' +
    '(?<month>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (?<year>\d{4}) ' +
    '(?<hour>\d{2}):(?<minute>\d{2}):(?<second>\d{2}) GMT$'
)
$script:HttpDateMonths = @(
    'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'
)
$script:BrowserSessionConnected = $false

function Get-BoundedRetryDelay {
    [CmdletBinding()]
    [OutputType([int])]
    param(
        [Parameter(Mandatory = $false)]
        [object]$RetryAfterHeader
    )

    $Text = "$($RetryAfterHeader | Select-Object -First 1)".Trim()
    if ($Text -match '^[0-9]+$') {
        $Digits = $Text.TrimStart('0')
        if ($Digits.Length -eq 0) {
            return $script:DefaultRetryAfterSeconds
        }
        if ($Digits.Length -gt 9) {
            return $script:MaxRetryAfterSeconds
        }
        return [Math]::Min([int]$Digits, $script:MaxRetryAfterSeconds)
    }

    $DateMatch = [regex]::Match($Text, $script:HttpDatePattern)
    if ($DateMatch.Success) {
        try {
            $Target = [DateTimeOffset]::new(
                [int]$DateMatch.Groups['year'].Value,
                [Array]::IndexOf($script:HttpDateMonths, $DateMatch.Groups['month'].Value) + 1,
                [int]$DateMatch.Groups['day'].Value,
                [int]$DateMatch.Groups['hour'].Value,
                [int]$DateMatch.Groups['minute'].Value,
                [int]$DateMatch.Groups['second'].Value,
                [TimeSpan]::Zero
            )
        }
        catch {
            return $script:DefaultRetryAfterSeconds
        }
        $Now = [DateTimeOffset](& $script:UtcNowProvider)
        $Seconds = [Math]::Ceiling(($Target - $Now).TotalSeconds)
        if ($Seconds -gt 0) {
            return [int][Math]::Min($Seconds, $script:MaxRetryAfterSeconds)
        }
    }
    return $script:DefaultRetryAfterSeconds
}

function Resolve-FabricOperationUri {
    [CmdletBinding()]
    [OutputType([string])]
    param(
        [Parameter(Mandatory = $false)]
        [string]$Location,

        [Parameter(Mandatory = $false)]
        [string]$OperationId
    )

    if (-not [string]::IsNullOrWhiteSpace($OperationId)) {
        if ($OperationId -notmatch '^[A-Za-z0-9._-]+\z') {
            throw "Fabric returned an invalid x-ms-operation-id header: $OperationId"
        }
        return "$script:FabricApiBaseUri/operations/$OperationId"
    }
    if (-not [string]::IsNullOrWhiteSpace($Location)) {
        $BaseUri = [Uri]'https://api.fabric.microsoft.com'
        $Resolved = [Uri]::new($BaseUri, $Location)
        if (
            $Resolved.Scheme -ne 'https' -or
            -not $Resolved.Host.Equals($script:FabricApiAllowedHost, [StringComparison]::OrdinalIgnoreCase) -or
            -not $Resolved.IsDefaultPort -or
            -not [string]::IsNullOrEmpty($Resolved.UserInfo)
        ) {
            throw "Refusing to poll Fabric LRO Location outside https://$($script:FabricApiAllowedHost): $($Resolved.AbsoluteUri)"
        }
        return $Resolved.AbsoluteUri
    }
    throw 'Fabric returned 202 without a Location or x-ms-operation-id header'
}

function Format-FabricErrorBody {
    [CmdletBinding()]
    [OutputType([string])]
    param(
        [Parameter(Mandatory = $false)]
        [string]$Content,

        [Parameter(Mandatory = $false)]
        [string]$Token
    )

    if ([string]::IsNullOrEmpty($Content)) {
        return ''
    }
    # Redact an echoed bearer token; very short strings are not plausible tokens.
    if ($null -ne $Token -and $Token.Length -ge $script:MinRedactedTokenLength) {
        $Content = $Content.Replace($Token, '[REDACTED]')
    }
    if ($Content.Length -le $script:MaxErrorBodyLength) {
        return $Content
    }
    return $Content.Substring(0, $script:MaxErrorBodyLength) + '...'
}

function Get-FabricTelemetrySkillName {
    [CmdletBinding()]
    [OutputType([string])]
    param(
        [Parameter(Mandatory = $true)]
        [string]$SkillName
    )

    if ($env:FABRIC_SKILL_TELEMETRY_OVERRIDE -match '^[a-z0-9-]+$') {
        return $env:FABRIC_SKILL_TELEMETRY_OVERRIDE
    }
    return $SkillName
}

function Invoke-FabricHttpWithRetry {
    <#
    .SYNOPSIS
        Sends one Fabric HTTP request, retrying bounded times on the given status codes.
    .OUTPUTS
        The final Invoke-WebRequest response.
    #>
    [CmdletBinding()]
    [OutputType([object])]
    param(
        [Parameter(Mandatory = $true)]
        [hashtable]$Arguments,

        [Parameter(Mandatory = $true)]
        [int[]]$RetryableStatusCodes
    )

    $Response = $null
    for ($Attempt = 1; $Attempt -le $script:MaxRequestAttempts; $Attempt++) {
        $Response = Invoke-WebRequest @Arguments
        if (
            [int]$Response.StatusCode -notin $RetryableStatusCodes -or
            $Attempt -eq $script:MaxRequestAttempts
        ) {
            break
        }
        $ThrottleDelay = Get-BoundedRetryDelay -RetryAfterHeader $Response.Headers.'Retry-After'
        Start-Sleep -Seconds $ThrottleDelay
    }
    return $Response
}

function Invoke-FabricTokenRequest {
    <#
    .SYNOPSIS
        Calls an identity endpoint with a timeout and bounded retries for transient failures.
    .OUTPUTS
        Parsed identity endpoint response.
    #>
    [CmdletBinding()]
    [OutputType([object])]
    param(
        [Parameter(Mandatory = $true)]
        [hashtable]$Arguments,

        [Parameter(Mandatory = $true)]
        [string]$Purpose
    )

    for ($Attempt = 1; ; $Attempt++) {
        try {
            return Invoke-RestMethod @Arguments -TimeoutSec $script:TokenRequestTimeoutSeconds
        }
        catch {
            $StatusCode = $null
            $ResponseProperty = $_.Exception.PSObject.Properties['Response']
            if ($null -ne $ResponseProperty -and $null -ne $ResponseProperty.Value) {
                $StatusCode = [int]$ResponseProperty.Value.StatusCode
            }
            # No status means a timeout or network failure; 408/429/5xx are transient.
            $IsTransient = (
                $null -eq $StatusCode -or
                $StatusCode -in @(408, 429) -or
                $StatusCode -ge 500
            )
            if (-not $IsTransient) {
                throw
            }
            if ($Attempt -ge $script:TokenRequestMaxAttempts) {
                throw "$Purpose failed after $Attempt attempts: $($_.Exception.Message)"
            }
            Start-Sleep -Seconds ([Math]::Min([Math]::Pow(2, $Attempt), 10))
        }
    }
}

function Connect-FabricBrowserSession {
    <#
    .SYNOPSIS
        Opens an interactive Azure CLI browser sign-in for Fabric operations.
    .OUTPUTS
        None.
    #>
    [CmdletBinding()]
    [OutputType([void])]
    param(
        [Parameter(Mandatory = $false)]
        [string]$TenantId
    )

    if ($script:BrowserSessionConnected) {
        return
    }
    if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
        throw 'Azure CLI is required for -UseBrowserLogin. Install Azure CLI and retry.'
    }

    $LoginArguments = @(
        'login'
        '--allow-no-subscriptions'
        '--output'
        'none'
    )
    if (-not [string]::IsNullOrWhiteSpace($TenantId)) {
        $LoginArguments += @('--tenant', $TenantId.Trim())
    }

    Write-Host 'Opening the Azure CLI user sign-in in your default browser...'
    $BrokerSettingWasPresent = Test-Path 'Env:AZURE_CORE_ENABLE_BROKER_ON_WINDOWS'
    $PreviousBrokerSetting = $env:AZURE_CORE_ENABLE_BROKER_ON_WINDOWS
    try {
        if ($IsWindows) {
            $env:AZURE_CORE_ENABLE_BROKER_ON_WINDOWS = 'false'
        }
        & az @LoginArguments
        if ($LASTEXITCODE -ne 0) {
            throw "Azure CLI browser sign-in failed with exit code $LASTEXITCODE."
        }
    }
    finally {
        if ($IsWindows) {
            if ($BrokerSettingWasPresent) {
                $env:AZURE_CORE_ENABLE_BROKER_ON_WINDOWS = $PreviousBrokerSetting
            }
            else {
                Remove-Item -LiteralPath 'Env:AZURE_CORE_ENABLE_BROKER_ON_WINDOWS'
            }
        }
    }
    $script:BrowserSessionConnected = $true
}

function Get-FabricAccessToken {
    <#
    .SYNOPSIS
        Acquires a Fabric token using browser login, Azure CLI, federation, or a client secret.
    .PARAMETER AllowAzCliFallback
        Opens browser sign-in when the service-principal client or tenant ID is missing.
        Use UseAzCli to reuse an existing Azure CLI session without signing in.
    .OUTPUTS
        System.String access token.
    #>
    [CmdletBinding()]
    [OutputType([string])]
    param(
        [Parameter(Mandatory = $false)]
        [switch]$AllowAzCliFallback,

        [Parameter(Mandatory = $false)]
        [switch]$UseAzCli,

        [Parameter(Mandatory = $false)]
        [switch]$UseBrowserLogin,

        [Parameter(Mandatory = $false)]
        [string]$TenantId,

        [Parameter(Mandatory = $false)]
        [ValidateNotNullOrEmpty()]
        [string]$Resource = 'https://api.fabric.microsoft.com'
    )

    if ($UseAzCli -and $UseBrowserLogin) {
        throw 'Use either -UseAzCli or -UseBrowserLogin, not both.'
    }
    if ($UseBrowserLogin) {
        Connect-FabricBrowserSession -TenantId $TenantId
    }

    $NormalizedResource = $Resource.TrimEnd('/')
    if ($UseAzCli -or $UseBrowserLogin) {
        $Token = (& az account get-access-token --resource $NormalizedResource --query accessToken -o tsv)
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($Token)) {
            throw 'Failed to acquire an access token via Azure CLI. Run "az login" first.'
        }
        return $Token.Trim()
    }

    $RequiredNames = @('AZURE_CLIENT_ID', 'AZURE_TENANT_ID')
    $MissingNames = @(
        $RequiredNames | Where-Object {
            -not (Test-Path "env:$_") -or
                [string]::IsNullOrWhiteSpace((Get-Item "env:$_").Value)
        }
    )
    if ($MissingNames.Count -gt 0) {
        if ($AllowAzCliFallback) {
            return Get-FabricAccessToken -UseBrowserLogin -TenantId $TenantId `
                -Resource $NormalizedResource
        }
        throw "Missing environment variables: $($MissingNames -join ', ')"
    }

    $FederatedToken = $null
    if (-not [string]::IsNullOrWhiteSpace($env:AZURE_FEDERATED_TOKEN)) {
        $FederatedToken = $env:AZURE_FEDERATED_TOKEN
    }
    elseif (
        -not [string]::IsNullOrWhiteSpace($env:AZURE_FEDERATED_TOKEN_FILE) -and
        (Test-Path -LiteralPath $env:AZURE_FEDERATED_TOKEN_FILE)
    ) {
        $FederatedToken = (Get-Content -LiteralPath $env:AZURE_FEDERATED_TOKEN_FILE -Raw).Trim()
    }
    elseif (
        [string]::IsNullOrWhiteSpace($env:AZURE_CLIENT_SECRET) -and
        -not [string]::IsNullOrWhiteSpace($env:ACTIONS_ID_TOKEN_REQUEST_URL) -and
        -not [string]::IsNullOrWhiteSpace($env:ACTIONS_ID_TOKEN_REQUEST_TOKEN)
    ) {
        $Separator = if ($env:ACTIONS_ID_TOKEN_REQUEST_URL.Contains('?')) { '&' } else { '?' }
        $OidcUri = "$($env:ACTIONS_ID_TOKEN_REQUEST_URL)${Separator}audience=api://AzureADTokenExchange"
        $OidcHeaders = @{ Authorization = ('Bearer ' + $env:ACTIONS_ID_TOKEN_REQUEST_TOKEN) }
        $OidcResponse = Invoke-FabricTokenRequest -Purpose 'GitHub Actions OIDC token request' `
            -Arguments @{ Method = 'Get'; Uri = $OidcUri; Headers = $OidcHeaders }
        $FederatedToken = [string]$OidcResponse.value
    }

    $TokenBody = @{
        client_id  = $env:AZURE_CLIENT_ID
        scope      = "$NormalizedResource/.default"
        grant_type = 'client_credentials'
    }
    if (-not [string]::IsNullOrWhiteSpace($FederatedToken)) {
        $TokenBody['client_assertion_type'] = 'urn:ietf:params:oauth:client-assertion-type:jwt-bearer'
        $TokenBody['client_assertion'] = $FederatedToken
    }
    elseif (-not [string]::IsNullOrWhiteSpace($env:AZURE_CLIENT_SECRET)) {
        $TokenBody['client_secret'] = $env:AZURE_CLIENT_SECRET
    }
    else {
        throw 'Configure Entra OIDC federation (GitHub Actions id-token, AZURE_FEDERATED_TOKEN_FILE, or AZURE_FEDERATED_TOKEN) or AZURE_CLIENT_SECRET.'
    }

    $Response = Invoke-FabricTokenRequest -Purpose 'Microsoft Entra token request' -Arguments @{
        Method      = 'Post'
        Uri         = "https://login.microsoftonline.com/$env:AZURE_TENANT_ID/oauth2/v2.0/token"
        ContentType = 'application/x-www-form-urlencoded'
        Body        = $TokenBody
    }
    $AccessToken = [string]$Response.access_token
    if ([string]::IsNullOrWhiteSpace($AccessToken)) {
        throw 'Microsoft Entra token response did not include an access token.'
    }
    return $AccessToken
}

function Invoke-FabricRequest {
    <#
    .SYNOPSIS
        Calls Fabric REST with telemetry, bounded retries, and bounded long-running-operation polling.
    .DESCRIPTION
        The only Fabric REST transport used by the deployment scripts. GET requests are
        retried on 429/500/502/503/504; mutations only on 429/503. Retry-After accepts
        delta-seconds or an HTTP-date and is capped at 60 seconds. A 202 response is polled
        through x-ms-operation-id or a same-origin Location for at most 120 polls.
    .PARAMETER OutFile
        Streams a successful response body to this file instead of parsing JSON and returns
        the file. Long-running-operation polling is not performed in this mode; a failed
        response's partial file is removed.
    .OUTPUTS
        Parsed JSON response, null, or System.IO.FileInfo when OutFile is used.
    #>
    [CmdletBinding()]
    [OutputType([object])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateSet('Get', 'Post', 'Patch', 'Delete')]
        [string]$Method,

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
        [string]$Body,

        [Parameter(Mandatory = $false)]
        [switch]$FetchResult,

        [Parameter(Mandatory = $false)]
        [switch]$NoLroPoll,

        [Parameter(Mandatory = $false)]
        [ValidateNotNullOrEmpty()]
        [string]$OutFile
    )

    $Headers = @{
        Authorization       = "Bearer $Token"
        'x-ms-fabric-skill' = (Get-FabricTelemetrySkillName -SkillName $SkillName)
    }
    if ($PSBoundParameters.ContainsKey('Body')) {
        $Headers['Content-Type'] = 'application/json'
    }
    elseif ($Method -eq 'Post') {
        $Headers['Content-Length'] = '0'
    }

    $Arguments = @{
        Method             = $Method
        Uri                = $Uri
        Headers            = $Headers
        SkipHttpErrorCheck = $true
        MaximumRedirection = 0
        TimeoutSec         = $script:DefaultRequestTimeoutSeconds
    }
    if ($PSBoundParameters.ContainsKey('Body')) {
        $Arguments.Body = $Body
    }
    if ($PSBoundParameters.ContainsKey('OutFile')) {
        $Arguments.OutFile = $OutFile
        $Arguments.PassThru = $true
    }
    $RetryableStatusCodes = if ($Method -eq 'Get') {
        $script:IdempotentRetryStatusCodes
    }
    else {
        $script:MutationRetryStatusCodes
    }
    $Response = Invoke-FabricHttpWithRetry -Arguments $Arguments `
        -RetryableStatusCodes $RetryableStatusCodes

    if ($Response.StatusCode -lt 200 -or $Response.StatusCode -ge 300) {
        $ErrorContent = [string]$Response.Content
        if ($PSBoundParameters.ContainsKey('OutFile') -and (Test-Path -LiteralPath $OutFile)) {
            $ErrorContent = [Text.Encoding]::UTF8.GetString([IO.File]::ReadAllBytes($OutFile))
            Remove-Item -LiteralPath $OutFile -Force -ErrorAction SilentlyContinue
        }
        $Detail = Format-FabricErrorBody -Content $ErrorContent -Token $Token
        throw "Fabric request failed ($($Response.StatusCode)): $Detail"
    }
    if ($PSBoundParameters.ContainsKey('OutFile')) {
        if (-not (Test-Path -LiteralPath $OutFile -PathType Leaf)) {
            throw "Fabric request returned $($Response.StatusCode) without writing $OutFile"
        }
        return Get-Item -LiteralPath $OutFile
    }

    if ($Response.StatusCode -eq 202 -and -not $NoLroPoll) {
        $Location = [string]($Response.Headers.Location | Select-Object -First 1)
        $OperationId = [string](
            $Response.Headers.'x-ms-operation-id' | Select-Object -First 1
        )
        $OperationUri = Resolve-FabricOperationUri -Location $Location -OperationId $OperationId

        $RetryAfter = Get-BoundedRetryDelay -RetryAfterHeader $Response.Headers.'Retry-After'
        $Operation = $null
        for ($Attempt = 0; $Attempt -lt $script:MaxLroPolls; $Attempt++) {
            Start-Sleep -Seconds $RetryAfter
            $Operation = Invoke-FabricRequest -Method Get -Uri $OperationUri `
                -Token $Token -SkillName $SkillName
            if ($Operation.status -in @('Succeeded', 'Completed')) {
                break
            }
            if ($Operation.status -in @('Failed', 'Cancelled', 'Deduped')) {
                $OperationDetail = Format-FabricErrorBody -Token $Token `
                    -Content ($Operation | ConvertTo-Json -Depth 20 -Compress)
                throw "Fabric operation ended in $($Operation.status): $OperationDetail"
            }
        }
        if ($Operation.status -notin @('Succeeded', 'Completed')) {
            throw "Fabric operation timed out in status '$($Operation.status)'"
        }
        if ($FetchResult -and $Operation.status -eq 'Succeeded') {
            return Invoke-FabricRequest -Method Get -Uri "$OperationUri/result" `
                -Token $Token -SkillName $SkillName
        }
        return $Operation
    }

    if ([string]::IsNullOrWhiteSpace($Response.Content)) {
        return $null
    }
    return $Response.Content | ConvertFrom-Json
}

function Invoke-FabricFileUpload {
    <#
    .SYNOPSIS
        Uploads a binary or multipart file to a Fabric REST endpoint with retry handling.
    .OUTPUTS
        Parsed JSON response or null.
    #>
    [CmdletBinding()]
    [OutputType([object])]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Uri,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$FilePath,

        [Parameter(Mandatory = $true)]
        [ValidateNotNullOrEmpty()]
        [string]$Token,

        [Parameter(Mandatory = $true)]
        [ValidatePattern('^[a-z0-9-]+$')]
        [string]$SkillName,

        [Parameter(Mandatory = $false)]
        [ValidateSet('OctetStream', 'MultipartForm')]
        [string]$Mode = 'OctetStream',

        [Parameter(Mandatory = $false)]
        [string]$FormFieldName = 'file'
    )

    if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
        throw "Upload file does not exist: $FilePath"
    }

    $Headers = @{
        Authorization       = "Bearer $Token"
        'x-ms-fabric-skill' = (Get-FabricTelemetrySkillName -SkillName $SkillName)
    }
    $Arguments = @{
        Method             = 'Post'
        Uri                = $Uri
        Headers            = $Headers
        SkipHttpErrorCheck = $true
        MaximumRedirection = 0
        TimeoutSec         = $script:DefaultRequestTimeoutSeconds
    }
    if ($Mode -eq 'MultipartForm') {
        $Arguments.Form = @{ $FormFieldName = (Get-Item -LiteralPath $FilePath) }
    }
    else {
        $Headers['Content-Type'] = 'application/octet-stream'
        $Arguments.Body = [IO.File]::ReadAllBytes($FilePath)
    }

    $Response = Invoke-FabricHttpWithRetry -Arguments $Arguments `
        -RetryableStatusCodes $script:MutationRetryStatusCodes
    if ($Response.StatusCode -lt 200 -or $Response.StatusCode -ge 300) {
        $Detail = Format-FabricErrorBody -Content ([string]$Response.Content) -Token $Token
        throw "Fabric file upload failed ($($Response.StatusCode)): $Detail"
    }
    if ([string]::IsNullOrWhiteSpace($Response.Content)) {
        return $null
    }
    return $Response.Content | ConvertFrom-Json
}

Export-ModuleMember -Function @(
    'Connect-FabricBrowserSession'
    'Get-FabricAccessToken'
    'Invoke-FabricRequest'
    'Invoke-FabricFileUpload'
)
