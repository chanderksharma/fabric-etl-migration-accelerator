"""Architecture gates: import layering between packages and a module size budget.

The import rules mirror the ``[tool.importlinter]`` contracts in ``pyproject.toml``; this
test needs no extra tooling, so the rules hold even where ``lint-imports`` is not installed.
Every import statement counts, including ones inside functions and ``TYPE_CHECKING`` blocks.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ACCELERATOR = ROOT / "src" / "accelerator"
PACKAGES = ROOT / "packages"

# The server mounts the UI: it may import only the router factory and the offline
# dashboard renderer. Nothing else in ``accelerator.ui`` is visible to the server.
SERVER_UI_ENTRY_POINTS = frozenset({"accelerator.ui.router", "accelerator.ui.offline_dashboard"})

# (importing package, forbidden package) pairs.
FORBIDDEN: tuple[tuple[str, str], ...] = (
    ("accelerator.runtime", "accelerator.server"),
    ("accelerator.runtime", "accelerator.ui"),
    ("accelerator.ui", "accelerator.server"),
    ("etl_migration_core", "etl_target_fabric"),
    ("etl_migration_core", "etl_source_databricks"),
    ("etl_migration_core", "etl_portfolio_assessment"),
)

# Deliberate exceptions to FORBIDDEN, as (importing module, imported module) with the reason.
ALLOWED_EXCEPTIONS: dict[tuple[str, str], str] = {
    ("etl_migration_core.contracts.spi", "etl_target_fabric.protocols"): (
        "deprecated AlteryxPathTargetEvaluator re-export: a lazy module __getattr__ that warns "
        "and falls back to a core implementation when the Fabric package is absent"
    ),
}

MAX_MODULE_LINES = 800
# Modules allowed over the size budget, with the reason. Shrink this list; do not grow it.
SIZE_ALLOWLIST: dict[str, str] = {}


def _module_name(path: Path, source_root: Path) -> str:
    parts = list(path.relative_to(source_root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _python_modules() -> Iterator[tuple[str, Path]]:
    for path in sorted(ACCELERATOR.rglob("*.py")):
        yield _module_name(path, ACCELERATOR.parent), path
    for source_root in sorted(PACKAGES.glob("*/src")):
        for path in sorted(source_root.rglob("*.py")):
            yield _module_name(path, source_root), path


def _imports(module: str, path: Path) -> set[str]:
    """Absolute names of every module ``path`` imports, relative imports resolved."""
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[: len(base) - (node.level - 1)]
                prefix = ".".join([*base, node.module] if node.module else base)
            else:
                prefix = node.module or ""
            found.add(prefix)
            # ``from package import module`` imports the submodule.
            found.update(f"{prefix}.{alias.name}" for alias in node.names if alias.name != "*")
    return found


def _within(name: str, package: str) -> bool:
    return name == package or name.startswith(f"{package}.")


IMPORTS: dict[str, tuple[Path, set[str]]] = {
    module: (path, _imports(module, path)) for module, path in _python_modules()
}


def _violations(importer: str, forbidden: str) -> list[str]:
    return sorted(
        f"{module} imports {name}"
        for module, (_path, names) in IMPORTS.items()
        if _within(module, importer)
        for name in names
        if _within(name, forbidden)
        and not any(
            module == allowed_importer and _within(name, allowed_target)
            for allowed_importer, allowed_target in ALLOWED_EXCEPTIONS
        )
    )


def test_import_scan_sees_the_known_edges() -> None:
    """Guard the scanner itself: a broken scan would make every rule pass vacuously."""
    assert "accelerator.ui.router" in IMPORTS["accelerator.server.app"][1]
    assert "accelerator.ui.routes.intake" in IMPORTS["accelerator.ui.router"][1]
    assert any(
        _within(name, "etl_migration_core")
        for module, (_path, names) in IMPORTS.items()
        if _within(module, "etl_target_fabric")
        for name in names
    )


@pytest.mark.parametrize(("importer", "forbidden"), FORBIDDEN, ids=lambda value: value)
def test_forbidden_imports(importer: str, forbidden: str) -> None:
    assert _violations(importer, forbidden) == []


def test_workspace_packages_never_import_the_application() -> None:
    offenders = sorted(
        f"{module} imports {name}"
        for module, (path, names) in IMPORTS.items()
        if path.is_relative_to(PACKAGES)
        for name in names
        if _within(name, "accelerator")
    )
    assert offenders == []


def test_server_reaches_the_ui_only_through_its_entry_points() -> None:
    offenders = sorted(
        f"{module} imports {name}"
        for module, (_path, names) in IMPORTS.items()
        if _within(module, "accelerator.server")
        for name in names
        if _within(name, "accelerator.ui")
        and name != "accelerator.ui"
        and not any(_within(name, entry) for entry in SERVER_UI_ENTRY_POINTS)
    )
    assert offenders == []


def test_accelerator_modules_stay_within_the_size_budget() -> None:
    sizes = {
        module: len(path.read_text(encoding="utf-8").splitlines())
        for module, (path, _names) in IMPORTS.items()
        if path.is_relative_to(ACCELERATOR)
    }
    oversized = {
        module: lines
        for module, lines in sizes.items()
        if lines > MAX_MODULE_LINES and module not in SIZE_ALLOWLIST
    }
    assert oversized == {}, f"Split these modules or justify them in SIZE_ALLOWLIST: {oversized}"
    stale = sorted(
        module for module in SIZE_ALLOWLIST if sizes.get(module, 0) <= MAX_MODULE_LINES
    )
    assert stale == [], f"Remove modules now within budget from SIZE_ALLOWLIST: {stale}"
