"""PySpark text builders shared by the Alteryx and IR compilers."""

from __future__ import annotations

import json
from collections.abc import Sequence


def pyspark_rename_chain(
    expr: str,
    renames: Sequence[tuple[str, str]],
    copies: Sequence[tuple[str, str]] = (),
    *,
    staged: bool,
    rename_tmp_prefix: str,
    copy_tmp_prefix: str = "__port_copy_",
) -> str:
    """Append column copies and renames to a DataFrame expression.

    Copies become ``withColumn(dst, F.col(src))`` and renames ``withColumnRenamed``.
    When ``staged`` (a target name is also a source name, e.g. swaps or chains) every
    column first moves to a numbered temporary name, then to its final name.
    """
    parts = [expr]
    if not staged:
        parts.extend(
            f".withColumn({json.dumps(dst)}, F.col({json.dumps(src)}))" for src, dst in copies
        )
        parts.extend(
            f".withColumnRenamed({json.dumps(src)}, {json.dumps(dst)})" for src, dst in renames
        )
        return "".join(parts)
    staged_copies: list[tuple[str, str]] = []
    for index, (src, dst) in enumerate(copies, start=1):
        tmp = f"{copy_tmp_prefix}{index}"
        parts.append(f".withColumn({json.dumps(tmp)}, F.col({json.dumps(src)}))")
        staged_copies.append((tmp, dst))
    staged_renames: list[tuple[str, str]] = []
    for index, (src, dst) in enumerate(renames, start=1):
        tmp = f"{rename_tmp_prefix}{index}"
        parts.append(f".withColumnRenamed({json.dumps(src)}, {json.dumps(tmp)})")
        staged_renames.append((tmp, dst))
    parts.extend(
        f".withColumnRenamed({json.dumps(tmp)}, {json.dumps(dst)})"
        for tmp, dst in (*staged_renames, *staged_copies)
    )
    return "".join(parts)


__all__ = ["pyspark_rename_chain"]
