"""Stateless single-shot CLI and JSON bridge for IDE and CI consumers."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from etl_portfolio_assessment.evidence.extractor import safe_text
from etl_portfolio_assessment.service.application import PortfolioAssessmentApplication

EXIT_OK = 0
EXIT_WORKFLOW_FAILURES = 1
EXIT_ERROR = 2


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command; exit 1 when some workflows failed and 2 when the command crashed."""
    parser = argparse.ArgumentParser(
        prog="etl-assess",
        description="Target-neutral ETL portfolio assessment CLI (stateless JSON output).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("preview", "assess", "evidence"):
        cmd = sub.add_parser(name)
        cmd.add_argument("path", type=Path)

    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return _run(args.command, args.path)
    except Exception as error:  # noqa: BLE001 - report a concise error instead of a traceback
        message = safe_text(f"{type(error).__name__}: {error}", 500)
        print(f"etl-assess: error: {message}", file=sys.stderr)
        return EXIT_ERROR


def _run(command: str, path: Path) -> int:
    app = PortfolioAssessmentApplication()
    if command == "preview":
        print(app.preview(path).model_dump_json(indent=2))
        return EXIT_OK
    if command == "assess":
        result = app.assess_neutral(path)
        print(result.model_dump_json(indent=2))
        return EXIT_WORKFLOW_FAILURES if result.failed_count else EXIT_OK
    items = app.inspect_evidence(path)
    evidence = [item.model_dump(mode="json") for item in items]
    print(json.dumps({"workflows": evidence}, indent=2))
    failed = any(item.parse_status == "failed" for item in items)
    return EXIT_WORKFLOW_FAILURES if failed else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
