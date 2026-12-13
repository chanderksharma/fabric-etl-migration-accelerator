"""Static and PowerShell contracts for GitHub Actions Fabric workflows."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
WORKFLOWS_ROOT = ROOT / ".github" / "workflows"


def _run_blocks(path: Path) -> list[str]:
    """Extract literal PowerShell blocks under GitHub Actions `run: |` steps."""
    lines = path.read_text(encoding="utf-8").splitlines()
    blocks: list[str] = []
    index = 0
    while index < len(lines):
        if lines[index].strip() == "run: |":
            indent = len(lines[index]) - len(lines[index].lstrip()) + 2
            index += 1
            block: list[str] = []
            while index < len(lines):
                line = lines[index]
                if line.strip() and len(line) - len(line.lstrip()) < indent:
                    break
                block.append(line[indent:] if len(line) >= indent else "")
                index += 1
            blocks.append("\n".join(block))
            continue
        index += 1
    return blocks


def test_github_workflows_have_valid_powershell_blocks() -> None:
    executable = shutil.which("pwsh")
    if executable is None:
        pytest.skip("PowerShell 7 is required to parse workflow script blocks")
    paths = [
        WORKFLOWS_ROOT / "deploy-fabric-artifacts.yml",
        WORKFLOWS_ROOT / "create-fabric-deployment-pipeline.yml",
        WORKFLOWS_ROOT / "promote-fabric-alm.yml",
    ]
    for path in paths:
        blocks = _run_blocks(path)
        assert blocks, f"No PowerShell blocks found in {path}"
        for block in blocks:
            command = (
                "$tokens=$null; $errors=$null; "
                "[System.Management.Automation.Language.Parser]::ParseInput("
                "$env:SCRIPT,[ref]$tokens,[ref]$errors)|Out-Null; "
                "if($errors.Count){$errors|ForEach-Object{$_.Message};exit 1}"
            )
            result = subprocess.run(
                [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
                cwd=ROOT,
                env=os.environ | {"SCRIPT": block},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert result.returncode == 0, f"{path}: {result.stdout} {result.stderr}"


def test_github_deploy_inputs_match_dispatch_contract() -> None:
    content = (WORKFLOWS_ROOT / "deploy-fabric-artifacts.yml").read_text(encoding="utf-8")
    for input_name in (
        "deployment_id",
        "FABRIC_WORKSPACE_ID",
        "artifact_root",
        "target",
        "workflow_filter",
        "conflict_behavior",
        "dry_run",
        "expected_commit",
        "publication_manifest_sha256",
    ):
        assert f"      {input_name}:" in content
    assert "id-token: write" in content
    assert "group: fabric-deploy-${{ inputs.FABRIC_WORKSPACE_ID }}" in content
    assert "cancel-in-progress: false" in content


@pytest.mark.parametrize(
    "workflow_name",
    [
        "deploy-fabric-artifacts.yml",
        "create-fabric-deployment-pipeline.yml",
        "promote-fabric-alm.yml",
    ],
)
def test_fabric_workflows_inject_client_secret_only_when_allowed(workflow_name: str) -> None:
    content = (WORKFLOWS_ROOT / workflow_name).read_text(encoding="utf-8")
    secret_lines = [line.strip() for line in content.splitlines() if "AZURE_CLIENT_SECRET:" in line]

    assert "id-token: write" in content
    assert secret_lines
    assert set(secret_lines) == {
        "AZURE_CLIENT_SECRET: ${{ vars.FABRIC_ALLOW_CLIENT_SECRET == 'true' "
        "&& secrets.AZURE_CLIENT_SECRET || '' }}"
    }


def test_github_revision_check_blocks_deployment_on_mismatch(tmp_path: Path) -> None:
    executable = shutil.which("pwsh")
    if executable is None:
        pytest.skip("PowerShell 7 is required to exercise workflow revision checks")
    git_env = os.environ | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    subprocess.run(
        ["git", "-c", "init.templateDir=", "init", "-q", str(tmp_path)],
        env=git_env,
        check=True,
        timeout=30,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Synthetic Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-q",
            "-m",
            "Synthetic test",
        ],
        cwd=tmp_path,
        env=git_env,
        check=True,
        timeout=30,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=tmp_path,
        env=git_env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("Assert-DeploymentRevision.ps1", "Assert-DeploymentPublication.ps1"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    (scripts / "Deploy-FabricArtifacts.ps1").write_text(
        "Set-Content -Path $env:MARKER -Value 'deployed'", encoding="utf-8"
    )
    marker = tmp_path / "deployed.txt"
    other = "0" * 40 if commit != "0" * 40 else "1" * 40
    verify_block, deploy_block = _run_blocks(WORKFLOWS_ROOT / "deploy-fabric-artifacts.yml")[:2]
    combined = f"{verify_block}\n{deploy_block}"
    for expected, source, success in [
        (commit, commit, True),
        (commit, other, False),
        (other, other, False),
        ("main", commit, False),
    ]:
        marker.unlink(missing_ok=True)
        result = subprocess.run(
            [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", combined],
            cwd=tmp_path,
            env=git_env
            | {
                "INPUT_EXPECTED_COMMIT": expected,
                "INPUT_PUBLICATION_MANIFEST_SHA256": "",
                "GITHUB_SHA": source,
                "FABRIC_WORKSPACE_ID": "synthetic-workspace",
                "INPUT_DEPLOYMENT_ID": "synthetic-run",
                "INPUT_ARTIFACT_ROOT": "artifacts",
                "INPUT_TARGET": "Notebook",
                "INPUT_WORKFLOW_FILTER": "*",
                "INPUT_CONFLICT_BEHAVIOR": "Fail",
                "INPUT_DRY_RUN": "false",
                "MARKER": str(marker),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert (result.returncode == 0) is success, result.stdout + result.stderr
        assert marker.exists() is success


def test_github_publication_guard_runs_before_deployment(tmp_path: Path) -> None:
    executable = shutil.which("pwsh")
    if executable is None:
        pytest.skip("PowerShell 7 is required to exercise workflow publication checks")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("Assert-DeploymentRevision.ps1", "Assert-DeploymentPublication.ps1"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    (scripts / "Deploy-FabricArtifacts.ps1").write_text(
        "Set-Content -Path $env:MARKER -Value 'deployed'", encoding="utf-8"
    )
    git_env = os.environ | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    subprocess.run(
        ["git", "-c", "init.templateDir=", "init", "-q", str(tmp_path)],
        env=git_env,
        check=True,
        timeout=30,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Synthetic Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-q",
            "-m",
            "Synthetic test",
        ],
        cwd=tmp_path,
        env=git_env,
        check=True,
        timeout=30,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=tmp_path,
        env=git_env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
    run_id, digest = "1" * 32, "2" * 64
    artifact_root = f"published-fabric-workflows/{run_id}/{digest}"
    root = tmp_path / "published-fabric-workflows" / run_id / digest
    root.mkdir(parents=True)
    artifact = root / "item.json"
    artifact.write_bytes(b"synthetic-definition")
    manifest = {
        "version": 1,
        "run_id": run_id,
        "files": [
            {
                "path": "item.json",
                "size_bytes": len(artifact.read_bytes()),
                "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
            }
        ],
    }
    manifest_path = root / "publication-manifest.json"
    manifest_path.write_bytes(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
    manifest_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    marker = tmp_path / "deployed.txt"
    verify_block, deploy_block = _run_blocks(WORKFLOWS_ROOT / "deploy-fabric-artifacts.yml")[:2]
    combined = f"{verify_block}\n{deploy_block}"
    environment = git_env | {
        "INPUT_EXPECTED_COMMIT": commit,
        "INPUT_PUBLICATION_MANIFEST_SHA256": manifest_hash,
        "GITHUB_SHA": commit,
        "FABRIC_WORKSPACE_ID": "synthetic-workspace",
        "INPUT_DEPLOYMENT_ID": "synthetic-run",
        "INPUT_ARTIFACT_ROOT": artifact_root,
        "INPUT_TARGET": "Notebook",
        "INPUT_WORKFLOW_FILTER": "*",
        "INPUT_CONFLICT_BEHAVIOR": "Fail",
        "INPUT_DRY_RUN": "false",
        "MARKER": str(marker),
    }

    def run_job(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        marker.unlink(missing_ok=True)
        return subprocess.run(
            [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", combined],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    result = run_job(environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.exists()
    artifact.write_bytes(b"synthetic-definitioN")
    assert run_job(environment).returncode != 0
    assert not marker.exists()
    assert run_job(environment | {"INPUT_EXPECTED_COMMIT": ""}).returncode != 0
    assert not marker.exists()
