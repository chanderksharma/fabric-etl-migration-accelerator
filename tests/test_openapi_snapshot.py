"""Exact OpenAPI surface snapshot for characterization during refactors.

``tests/test_openapi_contract.py`` asserts that key routes and fields exist. This module
records the whole current surface instead: every path and method, its operation id,
parameters, request body and response schemas (``$ref`` names or inline shapes), plus
each component schema's property and required-field names. Descriptions, summaries,
titles and examples are dropped so wording changes do not churn the snapshot.

Run ``python tests/test_openapi_snapshot.py`` to refresh the fixture after an
intentional API change.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from accelerator.api import app

ROOT = Path(__file__).parents[1]
SNAPSHOT_PATH = ROOT / "tests" / "fixtures" / "characterization" / "openapi-snapshot.json"
_DROPPED_KEYS = frozenset({"description", "summary", "title", "example", "examples"})
_REF_PREFIX = "#/components/schemas/"


def _strip(value: Any, *, names: bool = False) -> Any:
    """Drop prose keys; ``names`` marks a ``properties`` map whose keys are field names."""
    if isinstance(value, dict):
        stripped: dict[str, Any] = {}
        for key in sorted(value):
            if key in _DROPPED_KEYS and not names:
                continue
            item = value[key]
            if key == "$ref" and isinstance(item, str) and item.startswith(_REF_PREFIX):
                item = item.removeprefix(_REF_PREFIX)
            if names:
                stripped[key] = _strip(item)
            else:
                stripped[key] = _strip(item, names=key == "properties")
        return stripped
    if isinstance(value, list):
        return [_strip(item) for item in value]
    return value


def _content(content: dict[str, Any] | None) -> dict[str, Any]:
    return {
        media_type: _strip(body.get("schema", {}))
        for media_type, body in sorted((content or {}).items())
    }


def _operation(operation: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {
        "operation_id": operation.get("operationId"),
        "parameters": sorted(
            (_strip(parameter) for parameter in operation.get("parameters", [])),
            key=lambda parameter: (parameter.get("in", ""), parameter.get("name", "")),
        ),
        "responses": {
            status: _content(response.get("content"))
            for status, response in sorted(operation.get("responses", {}).items())
        },
    }
    body = operation.get("requestBody")
    if body is not None:
        normalized["request_body"] = {
            "required": bool(body.get("required", False)),
            "content": _content(body.get("content")),
        }
    extra = sorted(
        set(operation) - {"operationId", "parameters", "responses", "requestBody", *_DROPPED_KEYS}
    )
    for key in extra:
        normalized[key] = _strip(operation[key])
    return normalized


def _component(schema: dict[str, Any]) -> dict[str, Any]:
    shape: dict[str, Any] = {
        "type": schema.get("type"),
        "properties": sorted(schema.get("properties", {})),
        "required": sorted(schema.get("required", [])),
    }
    if "enum" in schema:
        shape["enum"] = schema["enum"]
    return shape


def _normalized_openapi() -> dict[str, Any]:
    schema = app.openapi()
    return {
        "openapi": schema["openapi"],
        "paths": {
            path: {method: _operation(operation) for method, operation in sorted(methods.items())}
            for path, methods in sorted(schema["paths"].items())
        },
        "components": {
            name: _component(component)
            for name, component in sorted(schema.get("components", {}).get("schemas", {}).items())
        },
    }


def _difference(expected: dict[str, Any], actual: dict[str, Any]) -> str:
    lines: list[str] = []
    for section in ("paths", "components"):
        expected_items, actual_items = expected[section], actual[section]
        missing = sorted(set(expected_items) - set(actual_items))
        extra = sorted(set(actual_items) - set(expected_items))
        changed = sorted(
            name
            for name in set(expected_items) & set(actual_items)
            if expected_items[name] != actual_items[name]
        )
        if missing:
            lines.append(f"{section} missing: " + ", ".join(missing))
        if extra:
            lines.append(f"{section} extra: " + ", ".join(extra))
        if changed:
            lines.append(f"{section} changed: " + ", ".join(changed))
    if expected["openapi"] != actual["openapi"]:
        lines.append(f"openapi {actual['openapi']} != {expected['openapi']}")
    return "\n".join(lines)


def test_openapi_surface_matches_the_characterization_snapshot() -> None:
    expected = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    actual = json.loads(json.dumps(_normalized_openapi()))
    difference = _difference(expected, actual)
    assert not difference, (
        difference + "\nIf intentional, run: python tests/test_openapi_snapshot.py"
    )
    assert actual == expected


def main() -> int:
    """Refresh the snapshot after an intentional API change. Not used by pytest."""
    payload = _normalized_openapi()
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOT_PATH.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    operations = sum(len(methods) for methods in payload["paths"].values())
    print(
        f"wrote {SNAPSHOT_PATH} paths={len(payload['paths'])} operations={operations} "
        f"components={len(payload['components'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
