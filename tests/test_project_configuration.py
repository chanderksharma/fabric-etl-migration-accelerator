"""Validate active project runtime declarations."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_active_project_targets_python_312() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert (ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.12"
    assert not (ROOT / "uv.lock").exists()
    assert "uv" not in pyproject.get("tool", {})
    assert pyproject["project"]["requires-python"] == ">=3.12"
    assert pyproject["tool"]["ruff"]["target-version"] == "py312"
    assert pyproject["tool"]["mypy"]["python_version"] == "3.12"

    github_ci_path = ROOT / ".github" / "workflows" / "ci.yml"
    if github_ci_path.exists():
        github_ci = github_ci_path.read_text(encoding="utf-8")
        assert 'python-version: "3.12"' in github_ci

    azure_ci = (ROOT / "azure-pipelines.yml").read_text(encoding="utf-8")
    assert 'versionSpec: "3.12"' in azure_ci
    assert "ruff check src packages tests examples" in azure_ci
    assert "uv " not in azure_ci

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in dockerfile
    assert "uv " not in dockerfile
    assert "USER accelerator" in dockerfile
    assert "ENV ACCELERATOR_MODE=server" in dockerfile
    assert "HEALTHCHECK" in dockerfile


def _requirement_lines(path: Path) -> set[str]:
    return {
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith(("#", "-"))
    }


def test_python_lock_inputs_mirror_pyproject_dependencies() -> None:
    root = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package_manifests = [
        tomllib.loads(path.read_text(encoding="utf-8"))
        for path in sorted((ROOT / "packages").glob("*/pyproject.toml"))
    ]
    workspace = {manifest["project"]["name"] for manifest in package_manifests}
    runtime = {
        dependency
        for manifest in [root, *package_manifests]
        for dependency in manifest["project"]["dependencies"]
        if re.split(r"[<>=!~\[;\s]", dependency, maxsplit=1)[0] not in workspace
    }

    assert _requirement_lines(ROOT / "requirements" / "runtime.in") == runtime
    assert _requirement_lines(ROOT / "requirements" / "dev.in") == set(
        root["project"]["optional-dependencies"]["dev"]
    )
    assert _requirement_lines(ROOT / "requirements" / "scale-out.in") == set(
        root["project"]["optional-dependencies"]["scale-out"]
    )


def test_ci_installs_third_party_python_packages_from_hash_locks() -> None:
    github_ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    azure_ci = (ROOT / "azure-pipelines.yml").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    for content in (github_ci, azure_ci):
        assert "pip install --require-hashes --no-deps -r requirements/dev.txt" in content
        assert "pip install --no-deps -r requirements-editable.txt" in content
        assert '-e ".[dev]"' not in content
        assert "install --no-cache-dir pip-audit" not in content
    assert "--require-hashes --no-deps -r /tmp/requirements/runtime.txt" in dockerfile
    assert "--require-hashes --no-deps -r /tmp/requirements/scale-out.txt" in dockerfile
    assert "pip install --no-cache-dir --no-index --no-deps" in dockerfile
    assert dockerfile.count("FROM python:3.12-slim@sha256:") == 2
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert "!requirements/runtime.txt" in dockerignore
    assert "!requirements/scale-out.txt" in dockerignore
    assert "foreach ($lock in 'runtime', 'dev', 'tools', 'scale-out')" in github_ci


def test_hatchling_builds_pin_supported_tomlkit() -> None:
    manifests = [
        ROOT / "pyproject.toml",
        *sorted((ROOT / "packages").glob("*/pyproject.toml")),
        *sorted((ROOT / "examples" / "plugins").glob("*/pyproject.toml")),
    ]

    for manifest in manifests:
        pyproject = tomllib.loads(manifest.read_text(encoding="utf-8"))
        assert "tomlkit==0.15.2" in pyproject["build-system"]["requires"]

