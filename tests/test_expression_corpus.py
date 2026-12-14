"""Expression corpus: every recorded source expression keeps its recorded Fabric translation.

``tests/fixtures/expression-corpus/*.json`` holds expressions from the sample workflows,
the test fixtures, literal and generated expressions from the test suites, and special
cases for every branch of the original regex translation ladders. Each entry records the
output for Dataflow (Power Query M) and Notebook (PySpark), including intentional
PowerCenter condition corrections. The compiler must reproduce each entry byte for byte.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from etl_target_fabric.compilers.emitters.alteryx_support import translate_expression
from etl_target_fabric.compilers.emitters.ir_support import (
    translate_powercenter_condition,
    translate_powercenter_expression,
)

CORPUS = Path(__file__).parent / "fixtures" / "expression-corpus"
TRANSLATORS: dict[str, Callable[[str, Any], str | None]] = {
    "alteryx": translate_expression,
    "powercenter": translate_powercenter_expression,
    "powercenter_condition": translate_powercenter_condition,
}


def _cases() -> list[Any]:
    cases = []
    for path in sorted(CORPUS.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        dialect = payload["dialect"]
        for index, entry in enumerate(payload["entries"]):
            for target, expected in sorted(entry["expected"].items()):
                cases.append(
                    pytest.param(
                        dialect,
                        target,
                        entry["expression"],
                        expected,
                        id=f"{path.stem}-{index}-{target}",
                    )
                )
    return cases


def test_corpus_covers_every_dialect_and_target() -> None:
    seen = {(case.values[0], case.values[1]) for case in _cases()}
    targets = ("dataflow", "notebook")
    assert seen == {(dialect, target) for dialect in TRANSLATORS for target in targets}


@pytest.mark.parametrize(("dialect", "target", "expression", "expected"), _cases())
def test_translation_matches_recorded_ladder_output(
    dialect: str, target: str, expression: str, expected: str | None
) -> None:
    assert TRANSLATORS[dialect](expression, target) == expected
