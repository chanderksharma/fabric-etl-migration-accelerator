"""Run the PowerShell Pester suites under ``tests/pester`` when Pester is installed.

The suites are written to run under Pester 3.4 (the version bundled with Windows) and Pester
5.x. The test is skipped when PowerShell 7 or the Pester module is unavailable.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
PESTER_DIR = ROOT / "tests" / "pester"

_RUNNER = r"""
$ErrorActionPreference = 'Stop'
$Pester = Get-Module -ListAvailable -Name Pester |
    Sort-Object -Property Version -Descending | Select-Object -First 1
if ($null -eq $Pester) {
    Write-Output 'PESTER_MISSING'
    exit 0
}
Import-Module $Pester.Path -Force
$Result = if ($Pester.Version.Major -ge 5) {
    Invoke-Pester -Path $env:PESTER_TESTS -PassThru -Output Detailed
}
else {
    Invoke-Pester -Script $env:PESTER_TESTS -PassThru
}
Write-Output "PESTER_RESULT passed=$($Result.PassedCount) failed=$($Result.FailedCount)"
"""


def test_pester_suites_pass() -> None:
    executable = shutil.which("pwsh")
    if executable is None:
        pytest.skip("PowerShell 7 is required to run the Pester suites")
    proc = subprocess.run(
        [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _RUNNER],
        cwd=ROOT,
        env={**os.environ, "PESTER_TESTS": str(PESTER_DIR)},
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    output = proc.stdout + proc.stderr
    if "PESTER_MISSING" in proc.stdout:
        pytest.skip("The Pester PowerShell module is not installed")
    assert proc.returncode == 0, output
    match = re.search(r"PESTER_RESULT passed=(\d+) failed=(\d+)", proc.stdout)
    assert match is not None, output
    assert int(match.group(2)) == 0, output
    assert int(match.group(1)) > 0, output
