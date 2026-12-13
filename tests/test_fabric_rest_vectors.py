"""Replay language-neutral Fabric REST status-code vectors against both Fabric REST clients.

``tests/fixtures/characterization/fabric-rest-sequences.json`` describes the retry,
throttling and long-running-operation contract (docs/Architecture/fabric-rest-client-contract.md)
of ``Invoke-FabricRequest`` in ``scripts/FabricApi.psm1`` and ``FabricClient.request`` in
``scripts/fabric_rest.py``. Each vector feeds a scripted sequence of HTTP responses to a mocked
transport (``Invoke-WebRequest`` for PowerShell, an injected transport for Python) and records
the requests made and the sleeps. All PowerShell vectors run in one process and are skipped
when PowerShell 7 is unavailable; the Python replay always runs.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest

ROOT = Path(__file__).parents[1]
VECTORS_PATH = ROOT / "tests" / "fixtures" / "characterization" / "fabric-rest-sequences.json"
CLIENT_PATH = ROOT / "scripts" / "fabric_rest.py"
_MARKER = "FABRIC_REST_VECTOR_RESULTS:"
_ALLOWED_PREFIX = "https://api.fabric.microsoft.com/"

_RUNNER = r"""
$ErrorActionPreference = 'Stop'
Remove-Item Env:FABRIC_SKILL_TELEMETRY_OVERRIDE -ErrorAction SilentlyContinue
Import-Module (Join-Path $PWD 'scripts/FabricApi.psm1') -Force
$FabricApiModule = Get-Module FabricApi
$Document = Get-Content -LiteralPath $env:FABRIC_REST_VECTORS -Raw | ConvertFrom-Json -Depth 64

function global:Start-Sleep {
    param([int]$Seconds, [int]$Milliseconds)
    $global:VectorSleeps.Add($Seconds)
}

function global:Invoke-WebRequest {
    param(
        $Method, $Uri, $Headers, $Body,
        [switch]$SkipHttpErrorCheck, $MaximumRedirection, $TimeoutSec
    )
    $global:VectorUris.Add([string]$Uri)
    if ($TimeoutSec -ne 60) { $global:VectorViolations.Add("TimeoutSec=$TimeoutSec") }
    if ($MaximumRedirection -ne 0) {
        $global:VectorViolations.Add("MaximumRedirection=$MaximumRedirection")
    }
    if (-not $SkipHttpErrorCheck) { $global:VectorViolations.Add('SkipHttpErrorCheck missing') }
    if ($Headers.Authorization -ne 'Bearer vector-token') {
        $global:VectorViolations.Add('Authorization header missing')
    }
    if ($Headers['x-ms-fabric-skill'] -ne 'vector-skill') {
        $global:VectorViolations.Add('x-ms-fabric-skill header missing')
    }
    if ($global:VectorIndex -ge $global:VectorQueue.Count) {
        throw "Vector responses exhausted at request $($global:VectorUris.Count): $Uri"
    }
    $Next = $global:VectorQueue[$global:VectorIndex]
    $global:VectorIndex++
    $ResponseHeaders = @{}
    foreach ($Header in $Next.headers.PSObject.Properties) {
        $ResponseHeaders[$Header.Name] = [string[]]@([string]$Header.Value)
    }
    return [pscustomobject]@{
        StatusCode = [int]$Next.status
        Headers    = $ResponseHeaders
        Content    = if ($null -eq $Next.body) { '' } else { [string]$Next.body }
    }
}

$Results = foreach ($Vector in $Document.vectors) {
    $global:VectorQueue = [System.Collections.Generic.List[object]]::new()
    foreach ($Response in $Vector.responses) {
        $Repeat = if ($null -ne $Response.repeat) { [int]$Response.repeat } else { 1 }
        for ($Index = 0; $Index -lt $Repeat; $Index++) { $global:VectorQueue.Add($Response) }
    }
    $global:VectorIndex = 0
    $VectorNow = $null
    if ($null -ne $Vector.PSObject.Properties['now']) {
        # ConvertFrom-Json may already have converted the ISO 8601 string to a DateTime.
        $VectorNow = if ($Vector.now -is [datetime]) {
            [DateTimeOffset]::new($Vector.now.ToUniversalTime())
        }
        else {
            [DateTimeOffset]::Parse(
                [string]$Vector.now, [Globalization.CultureInfo]::InvariantCulture
            )
        }
    }
    & $FabricApiModule {
        param($Now)
        $script:UtcNowProvider = if ($null -eq $Now) {
            { [DateTimeOffset]::UtcNow }
        }
        else {
            { $Now }.GetNewClosure()
        }
    } $VectorNow
    $global:VectorUris = [System.Collections.Generic.List[string]]::new()
    $global:VectorSleeps = [System.Collections.Generic.List[int]]::new()
    $global:VectorViolations = [System.Collections.Generic.List[string]]::new()
    $Parameters = @{
        Method    = $Vector.request.method
        Uri       = $Vector.request.uri
        Token     = 'vector-token'
        SkillName = 'vector-skill'
    }
    if ($Vector.request.fetch_result) { $Parameters.FetchResult = $true }
    if ($Vector.request.no_lro_poll) { $Parameters.NoLroPoll = $true }
    $Outcome = 'success'
    $Message = $null
    $Result = $null
    try {
        $Result = Invoke-FabricRequest @Parameters
    }
    catch {
        $Outcome = 'error'
        $Message = $_.Exception.Message
    }
    [ordered]@{
        name          = $Vector.name
        outcome       = $Outcome
        error         = $Message
        request_uris  = @($global:VectorUris)
        sleep_seconds = @($global:VectorSleeps)
        violations    = @($global:VectorViolations)
        result        = $Result
    }
}
$_marker = '__MARKER__'
Write-Output ($_marker + (ConvertTo-Json -InputObject @($Results) -Depth 64 -Compress))
""".replace("__MARKER__", _MARKER)


def _load() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(VECTORS_PATH.read_text(encoding="utf-8")))


_VECTORS: list[dict[str, Any]] = _load()["vectors"]


@pytest.fixture(scope="module")
def replayed() -> dict[str, dict[str, Any]]:
    executable = shutil.which("pwsh")
    if executable is None:
        pytest.skip("PowerShell 7 is required to replay FabricApi.psm1 vectors")
    proc = subprocess.run(
        [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _RUNNER],
        cwd=ROOT,
        env={**os.environ, "FABRIC_REST_VECTORS": str(VECTORS_PATH)},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    line = next((item for item in proc.stdout.splitlines() if item.startswith(_MARKER)), None)
    assert line is not None, proc.stdout + proc.stderr
    results = cast(list[dict[str, Any]], json.loads(line.removeprefix(_MARKER)))
    return {str(item["name"]): item for item in results}


def test_vectors_are_internally_consistent() -> None:
    names = [vector["name"] for vector in _VECTORS]
    assert len(names) == len(set(names))
    for vector in _VECTORS:
        expected = vector["expected"]
        responses = sum(response.get("repeat", 1) for response in vector["responses"])
        assert expected["request_count"] == responses, vector["name"]
        assert expected["outcome"] in {"success", "error"}, vector["name"]
        assert ("error_contains" in expected) == (expected["outcome"] == "error"), vector["name"]
        if "sleep_seconds" in expected and "total_sleep_seconds" in expected:
            assert sum(expected["sleep_seconds"]) == expected["total_sleep_seconds"]


def _load_client() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fabric_rest_vectors_client", CLIENT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_CLIENT = _load_client()


def _replay_python(vector: dict[str, Any]) -> dict[str, Any]:
    queue = [response for response in vector["responses"] for _ in range(response.get("repeat", 1))]
    uris: list[str] = []
    sleeps: list[int] = []
    violations: list[str] = []

    def transport(
        method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float
    ) -> Any:
        uris.append(url)
        if timeout != 60:
            violations.append(f"timeout={timeout}")
        if headers.get("Authorization") != "Bearer vector-token":
            violations.append("Authorization header missing")
        if headers.get("x-ms-fabric-skill") != "vector-skill":
            violations.append("x-ms-fabric-skill header missing")
        if not queue:
            raise AssertionError(f"Vector responses exhausted at request {len(uris)}: {url}")
        response = queue.pop(0)
        body = "" if response.get("body") is None else str(response["body"])
        return _CLIENT.HttpResponse(
            int(response["status"]), dict(response["headers"]), body.encode("utf-8")
        )

    def sleep(seconds: float) -> None:
        assert seconds == int(seconds), seconds
        sleeps.append(int(seconds))

    clock = time.time
    if "now" in vector:
        pinned = datetime.fromisoformat(vector["now"].replace("Z", "+00:00")).timestamp()

        def clock() -> float:
            return pinned

    client = _CLIENT.FabricClient(
        "vector-token", skill_name="vector-skill", transport=transport, sleep=sleep, clock=clock
    )
    request = vector["request"]
    outcome, message, result = "success", None, None
    try:
        result = client.request(
            request["method"].upper(),
            request["uri"],
            poll_lro=not request.get("no_lro_poll", False),
            fetch_result=bool(request.get("fetch_result", False)),
        )
    except _CLIENT.FabricRestError as error:
        outcome, message = "error", str(error)
    return {
        "name": vector["name"],
        "outcome": outcome,
        "error": message,
        "request_uris": uris,
        "sleep_seconds": sleeps,
        "violations": violations,
        "result": result,
    }


def _assert_vector(actual: dict[str, Any], vector: dict[str, Any]) -> None:
    expected = vector["expected"]

    assert actual["violations"] == []
    assert all(uri.startswith(_ALLOWED_PREFIX) for uri in actual["request_uris"])
    assert actual["outcome"] == expected["outcome"], actual["error"]
    assert len(actual["request_uris"]) == expected["request_count"]
    if expected["outcome"] == "error":
        assert expected["error_contains"] in actual["error"]
        if "error_not_contains" in expected:
            assert expected["error_not_contains"] not in actual["error"]
    else:
        assert actual["error"] is None
    if "total_sleep_seconds" in expected:
        assert sum(actual["sleep_seconds"]) == expected["total_sleep_seconds"]
    if "sleep_seconds" in expected:
        assert actual["sleep_seconds"] == expected["sleep_seconds"]
    if "request_uris" in expected:
        assert actual["request_uris"] == expected["request_uris"]
    if "result" in expected:
        assert actual["result"] == expected["result"]


@pytest.mark.parametrize("vector", _VECTORS, ids=[vector["name"] for vector in _VECTORS])
def test_fabric_rest_vector(vector: dict[str, Any], replayed: dict[str, dict[str, Any]]) -> None:
    _assert_vector(replayed[vector["name"]], vector)


@pytest.mark.parametrize("vector", _VECTORS, ids=[vector["name"] for vector in _VECTORS])
def test_python_fabric_rest_vector(vector: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FABRIC_SKILL_TELEMETRY_OVERRIDE", raising=False)
    _assert_vector(_replay_python(vector), vector)
