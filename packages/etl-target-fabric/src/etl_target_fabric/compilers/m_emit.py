"""Power Query M text builders shared by the Alteryx and IR compilers."""

from __future__ import annotations

from collections.abc import Iterable

from etl_target_fabric.compilers.m_literals import m_string, m_text_is_well_formed

M_NOT_WELL_FORMED = "Generated Power Query M is not well-formed"


def format_m_shared_query(query_name: str, steps: list[str], result: str) -> str:
    """Render ``shared <name> = let <steps> in <result>;``.

    Each step is stripped and any embedded line breaks are re-indented so multi-line
    steps stay inside the ``let`` block.
    """
    if not steps:
        return f"shared {query_name} = {result};"
    formatted = ",\n".join("    " + step.strip().replace("\n", "\n    ") for step in steps)
    return f"shared {query_name} = let\n{formatted}\nin\n    {result};"


def m_pair_list(pairs: Iterable[tuple[str, str]]) -> str:
    """Render ``{"a", "b"}, {"c", "d"}`` (without the outer list braces)."""
    return ", ".join("{" + m_string(left) + ", " + m_string(right) + "}" for left, right in pairs)


def m_must_fail_closed(target: str, validation_state: str, code: str) -> bool:
    """Return whether a generated dataflow candidate has lexically invalid M text."""
    return (
        target == "dataflow"
        and validation_state == "generated_unvalidated"
        and not m_text_is_well_formed(code)
    )


__all__ = ["M_NOT_WELL_FORMED", "format_m_shared_query", "m_must_fail_closed", "m_pair_list"]
