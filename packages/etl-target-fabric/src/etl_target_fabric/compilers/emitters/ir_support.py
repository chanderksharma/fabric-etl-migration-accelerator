"""PowerCenter-dialect translation and port-mapping helpers used by the IR emitters.

Shared by the compiler (``compilers/ir.py``) and the per-operation emitters. Expression
shapes come from the shared grammar in ``expr_ast``/``expr_dialects``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Literal

from etl_migration_core.contracts.ir import EtlEdge, EtlNode
from etl_target_fabric.compilers.codegen_common import (
    split_top_level_arguments,
    unique_numbered_name,
)
from etl_target_fabric.compilers.expr_ast import (
    POWERCENTER,
    split_powercenter_conjunction,
    translate_expression_ast,
)
from etl_target_fabric.compilers.expr_dialects import (
    NO_MATCH,
    powercenter_trimmed_field,
    translate_powercenter_condition_shape,
    translate_powercenter_shape,
)
from etl_target_fabric.compilers.m_emit import m_pair_list
from etl_target_fabric.compilers.m_literals import m_string
from etl_target_fabric.compilers.py_emit import pyspark_rename_chain

TranslationTarget = Literal["dataflow", "notebook"]
_ANY_QUOTE = frozenset({"'", '"'})


def string_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(item)
        for key, item in value.items()
        if isinstance(item, str)
    }



def sql_query(node: EtlNode) -> str | None:
    metadata = string_map(node.properties.get("metadata_extensions"))
    query = metadata.get("SQL_Query", "").strip()
    return query or None



def filter_condition(node: EtlNode) -> str:
    for key in ("condition", "Filter Condition", "filterCondition"):
        value = node.properties.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""



def local_variable_names(node: EtlNode) -> list[str]:
    raw = node.properties.get("local_variable_ports")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if isinstance(item, str) and item]



def expression_fields(
    node: EtlNode,
    target: TranslationTarget,
) -> list[tuple[str, str]] | None:
    if not node.ports:
        return None
    fields: list[tuple[str, str]] = []
    for port in node.ports:
        if port.direction == "input" or not port.expression:
            continue
        expression = port.expression.strip()
        if expression.casefold() == port.name.casefold():
            continue
        translated = translate_powercenter_expression(expression, target)
        if translated is None:
            return None
        fields.append((port.name, translated))
    return fields



def translate_powercenter_expression(
    expression: str,
    target: TranslationTarget,
) -> str | None:
    """Translate one PowerCenter port expression; None when unsupported.

    Shapes come from the shared expression grammar (``expr_dialects``). The IIF,
    date-format, and ``a + b`` shapes below stay patterns: they accept spellings the
    grammar rejects or reads differently (a split that ignores nesting, mixed quote
    marks, empty ``+`` operands).
    """
    value = POWERCENTER.prepare(expression)
    shaped = translate_powercenter_shape(value, target)
    if shaped is not NO_MATCH:
        return shaped

    iif_arguments = function_arguments(value, "IIF")
    if iif_arguments is not None and len(iif_arguments) == 3:
        condition = translate_powercenter_condition(iif_arguments[0], target)
        when_true = translate_powercenter_expression(iif_arguments[1], target)
        when_false = translate_powercenter_expression(iif_arguments[2], target)
        if condition is None or when_true is None or when_false is None:
            return None
        if target == "dataflow":
            return f"if {condition} then {when_true} else {when_false}"
        return f"F.when({condition}, {when_true}).otherwise({when_false})"

    is_date = re.fullmatch(
        r"(?i)IS_DATE\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
        r"['\"]YYYYMMDD['\"]\s*\)",
        value,
    )
    if is_date:
        field_name = is_date.group(1)
        if target == "dataflow":
            return (
                "if (try Date.FromText("
                f'Text.From(Record.Field(_, "{field_name}")), '
                '[Format="yyyyMMdd", Culture="en-US"]) '
                'otherwise null) <> null then "1" else "0"'
            )
        return (
            f'F.when(F.to_date(F.col("{field_name}"), "yyyyMMdd").isNotNull(), '
            'F.lit("1")).otherwise(F.lit("0"))'
        )

    month_date = re.fullmatch(
        r"(?i)TRUNC\(\s*TO_DATE\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
        r"['\"]YYYYMMDD['\"]\s*\)\s*,\s*['\"]MM['\"]\s*\)",
        value,
    )
    if month_date:
        field_name = month_date.group(1)
        if target == "dataflow":
            return (
                "try Date.StartOfMonth(Date.FromText("
                f'Text.From(Record.Field(_, "{field_name}")), '
                '[Format="yyyyMMdd", Culture="en-US"])) otherwise null'
            )
        return f'F.trunc(F.to_date(F.col("{field_name}"), "yyyyMMdd"), "month")'

    date_text = re.fullmatch(
        r"(?i)TO_CHAR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
        r"['\"]YYYYMMDD['\"]\s*\)",
        value,
    )
    if date_text:
        field_name = date_text.group(1)
        if target == "dataflow":
            return (
                f'try Date.ToText(Date.From(Record.Field(_, "{field_name}")), '
                '"yyyyMMdd") otherwise null'
            )
        return f'F.date_format(F.col("{field_name}"), "yyyyMMdd")'

    date_match = re.fullmatch(
        r"(?i)to_date\(\s*(.+?)\s*,\s*['\"]DD-MON-YYYY['\"]\s*\)",
        value,
    )
    if date_match:
        date_source = date_match.group(1).strip()
        date_field = powercenter_trimmed_field(date_source) or (
            date_source
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", date_source)
            else None
        )
        if date_field is None:
            return None
        if target == "dataflow":
            return (
                "try Date.FromText("
                f'Text.Trim(Text.From(Record.Field(_, "{date_field}"))), '
                '[Format="dd-MMM-yyyy", Culture="en-US"]) otherwise null'
            )
        return f'F.to_date(F.col("{date_field}"), "dd-MMM-yyyy")'

    operands = [
        item.strip()
        for item in value.split("+")
        if item.strip()
    ]
    if len(operands) > 1 and all(
        re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item) for item in operands
    ):
        if target == "dataflow":
            return " + ".join(
                f'Number.From(Record.Field(_, "{item}"))' for item in operands
            )
        return " + ".join(f'F.col("{item}")' for item in operands)

    return translate_expression_ast(value, target)



def function_arguments(value: str, name: str) -> list[str] | None:
    prefix = f"{name}("
    if not value.upper().startswith(prefix) or not value.endswith(")"):
        return None
    arguments, balanced = split_top_level_arguments(value[len(prefix) : -1], _ANY_QUOTE)
    return arguments if balanced else None



def translate_powercenter_condition(
    expression: str,
    target: TranslationTarget,
) -> str | None:
    value = expression.strip()
    parts = split_powercenter_conjunction(value)
    if parts:
        translated = [_translate_powercenter_predicate(part, target) for part in parts]
        if any(part is None for part in translated):
            return None
        operator = " and " if target == "dataflow" else " & "
        return operator.join(f"({part})" for part in translated if part is not None)
    return _translate_powercenter_predicate(value, target)


def _translate_powercenter_predicate(value: str, target: TranslationTarget) -> str | None:
    shaped = translate_powercenter_condition_shape(value, target)
    if shaped is not NO_MATCH:
        return shaped
    cond_result = translate_comparison(value, target)
    if cond_result is not None:
        return cond_result
    return translate_expression_ast(value, target)



def translate_comparison(
    expression: str,
    target: TranslationTarget,
) -> str | None:
    match = re.fullmatch(
        r"\[?([A-Za-z_][A-Za-z0-9_]*)\]?\s*(>=|<=|!=|==|=|>|<)\s*"
        r"(?:'([^']*)'|\"([^\"]*)\"|(-?[0-9]+(?:\.[0-9]+)?))",
        expression.strip(),
    )
    if not match:
        return None
    field, operator, single, double, number = match.groups()
    value = single if single is not None else double if double is not None else number
    assert value is not None
    is_number = number is not None
    if target == "dataflow":
        m_operator = "<>" if operator == "!=" else "=" if operator in {"=", "=="} else operator
        literal = value if is_number else m_string(value)
        return f'Record.Field(_, "{field}") {m_operator} {literal}'
    py_operator = "==" if operator == "=" else operator
    literal = value if is_number else json.dumps(value)
    return f'F.col("{field}") {py_operator} F.lit({literal})'



def translate_powercenter_agg(
    expression: str,
    target: TranslationTarget,
) -> str | None:
    """Translate a bounded PowerCenter Aggregator output expression."""
    value = expression.strip()
    if not value:
        return None
    agg_match = re.fullmatch(
        r"(?i)(SUM|COUNT|MAX|MIN|AVG)\(\s*(\*|[A-Za-z_][A-Za-z0-9_]*)\s*\)"
        r"(?:\s*([+\-])\s*([0-9]+(?:\.[0-9]+)?))?",
        value,
    )
    if agg_match:
        func, col, op, offset = agg_match.groups()
        fn = func.upper()
        if col == "*" and fn != "COUNT":
            return None
        if target == "notebook":
            if fn == "COUNT":
                base = "F.count(F.lit(1))" if col == "*" else f"F.count(F.col({json.dumps(col)}))"
            elif fn == "SUM":
                base = f"F.sum(F.col({json.dumps(col)}).cast('double'))"
            elif fn == "AVG":
                base = f"F.avg(F.col({json.dumps(col)}).cast('double'))"
            elif fn == "MAX":
                base = f"F.max(F.col({json.dumps(col)}))"
            else:
                base = f"F.min(F.col({json.dumps(col)}))"
            return f"({base} {op} F.lit({offset}))" if op and offset else base
        if fn == "COUNT":
            base = (
                "Table.RowCount(_)"
                if col == "*"
                else f"List.NonNullCount(Table.Column(_, {m_string(col)}))"
            )
        elif fn == "SUM":
            base = f"List.Sum(List.Transform(Table.Column(_, {m_string(col)}), Number.From))"
        elif fn == "AVG":
            base = f"List.Average(List.Transform(Table.Column(_, {m_string(col)}), Number.From))"
        elif fn == "MAX":
            base = f"List.Max(Table.Column(_, {m_string(col)}))"
        else:
            base = f"List.Min(Table.Column(_, {m_string(col)}))"
        return f"({base} {op} {offset})" if op and offset else base
    if re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
        return f"F.lit({value})" if target == "notebook" else value
    str_match = re.fullmatch(r"'([^']*)'|\"([^\"]*)\"", value)
    if str_match:
        raw = str_match.group(1) if str_match.group(1) is not None else str_match.group(2)
        return f"F.lit({json.dumps(raw)})" if target == "notebook" else m_string(raw)
    return None



def port_rename_plan(
    edges: list[EtlEdge],
    by_id: Mapping[str, EtlNode],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], bool]:
    """Compute safe (renames, copies, needs_staging) for connector field mappings."""
    kept_sources: set[str] = set()
    raw_pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for edge in edges:
        src_port = (edge.source_port or "").strip()
        dst_port = (edge.target_port or "").strip()
        if not src_port or not dst_port:
            continue
        if src_port == dst_port:
            kept_sources.add(src_port)
            continue
        upstream = by_id.get(edge.source)
        if upstream is not None and upstream.operation == "router":
            ref_fields = string_map(upstream.properties.get("port_ref_fields"))
            if ref_fields.get(src_port) == dst_port:
                kept_sources.add(dst_port)
                continue
        pair = (src_port, dst_port)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            raw_pairs.append(pair)
    if not raw_pairs:
        return [], [], False
    src_counts: dict[str, int] = {}
    for src_port, _ in raw_pairs:
        src_counts[src_port] = src_counts.get(src_port, 0) + 1
    all_sources = kept_sources | set(src_counts)
    renames: list[tuple[str, str]] = []
    copies: list[tuple[str, str]] = []
    used_targets: set[str] = set(kept_sources)
    for src_port, dst_port in raw_pairs:
        if dst_port in used_targets:
            continue
        used_targets.add(dst_port)
        if src_port not in kept_sources and src_counts[src_port] == 1:
            renames.append((src_port, dst_port))
        else:
            copies.append((src_port, dst_port))
    all_targets = {dst for _, dst in renames} | {dst for _, dst in copies}
    needs_staging = bool(all_targets & all_sources)
    return renames, copies, needs_staging



def apply_m_port_renames(
    source_ident: str,
    step_prefix: str,
    edges: list[EtlEdge],
    by_id: Mapping[str, EtlNode],
    used_step_names: set[str],
) -> tuple[list[str], str]:
    renames, copies, needs_staging = port_rename_plan(edges, by_id)
    if not renames and not copies:
        return [], source_ident
    steps: list[str] = []
    current = source_ident
    if not needs_staging:
        for index, (src_port, dst_port) in enumerate(copies, start=1):
            step = unique_numbered_name(f"{step_prefix}_copy{index}", used_step_names)
            steps.append(
                f"{step} = Table.AddColumn({current}, {m_string(dst_port)}, "
                f"each Record.Field(_, {m_string(src_port)}))"
            )
            current = step
        if renames:
            step = unique_numbered_name(f"{step_prefix}_renamed", used_step_names)
            pairs = m_pair_list(renames)
            steps.append(
                f"{step} = Table.RenameColumns({current}, {{{pairs}}}, MissingField.Ignore)"
            )
            current = step
        return steps, current
    # Stage chains/swaps (e.g. A->B, B->C or A->B, B->A) through temporary names.
    staged_copies: list[tuple[str, str]] = []
    for index, (src_port, dst_port) in enumerate(copies, start=1):
        tmp_col = f"__port_copy_{index}"
        step = unique_numbered_name(f"{step_prefix}_stage_copy{index}", used_step_names)
        steps.append(
            f"{step} = Table.AddColumn({current}, {m_string(tmp_col)}, "
            f"each Record.Field(_, {m_string(src_port)}))"
        )
        current = step
        staged_copies.append((tmp_col, dst_port))
    staged_renames: list[tuple[str, str]] = []
    if renames:
        phase1_pairs: list[tuple[str, str]] = []
        for index, (src_port, dst_port) in enumerate(renames, start=1):
            tmp_col = f"__port_ren_{index}"
            phase1_pairs.append((src_port, tmp_col))
            staged_renames.append((tmp_col, dst_port))
        step = unique_numbered_name(f"{step_prefix}_stage_ren", used_step_names)
        steps.append(
            f"{step} = Table.RenameColumns({current}, {{{m_pair_list(phase1_pairs)}}}, "
            "MissingField.Ignore)"
        )
        current = step
    final_pairs = m_pair_list((*staged_renames, *staged_copies))
    step = unique_numbered_name(f"{step_prefix}_renamed", used_step_names)
    steps.append(
        f"{step} = Table.RenameColumns({current}, {{{final_pairs}}}, MissingField.Ignore)"
    )
    return steps, step



def apply_pyspark_port_renames(
    source_expr: str,
    edges: list[EtlEdge],
    by_id: Mapping[str, EtlNode],
) -> str:
    renames, copies, needs_staging = port_rename_plan(edges, by_id)
    if not renames and not copies:
        return source_expr
    return pyspark_rename_chain(
        source_expr,
        renames,
        copies,
        staged=needs_staging,
        rename_tmp_prefix="__port_ren_",
        copy_tmp_prefix="__port_copy_",
    )



def parse_joiner_condition(
    condition: str,
) -> list[tuple[str, str]] | None:
    text = condition.strip()
    if not text:
        return None
    clauses = re.split(r"(?i)\s+AND\s+", text)
    pairs: list[tuple[str, str]] = []
    for clause in clauses:
        match = re.fullmatch(
            r"\(?\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)?",
            clause.strip(),
        )
        if not match:
            return None
        pairs.append((match.group(1), match.group(2)))
    return pairs or None



def resolve_joiner_spec(
    node: EtlNode,
    sources: list[str],
    incoming_edges: list[EtlEdge],
    source_for_edge: dict[int, str],
) -> tuple[str, str, list[str], list[str], str, str, list[EtlEdge], list[EtlEdge]] | None:
    """Resolve joiner sides, keys, join kinds, and per-side incoming edges."""
    if len(sources) != 2:
        return None
    raw_condition = node.properties.get("Join Condition") or node.properties.get("joinCondition")
    if not isinstance(raw_condition, str):
        return None
    key_pairs = parse_joiner_condition(raw_condition)
    if not key_pairs:
        return None
    raw_type = node.properties.get("Join Type") or node.properties.get("joinType") or "Normal Join"
    join_type = str(raw_type).strip().casefold()
    join_modes: dict[str, tuple[str, str, bool]] = {
        "normal join": ("inner", "JoinKind.Inner", False),
        "inner": ("inner", "JoinKind.Inner", False),
        "detail outer join": ("left", "JoinKind.LeftOuter", False),
        "master outer join": ("left", "JoinKind.LeftOuter", True),
        "full outer join": ("outer", "JoinKind.FullOuter", False),
    }
    mode = join_modes.get(join_type)
    if mode is None:
        return None
    py_how, m_kind, swap_sides = mode
    edges_by_src: dict[str, list[EtlEdge]] = {src: [] for src in sources}
    for index, edge in enumerate(incoming_edges):
        resolved = source_for_edge.get(index)
        if resolved in edges_by_src:
            edges_by_src[resolved].append(edge)
    raw_master = node.properties.get("master_ports")
    master_ports = (
        {str(port) for port in raw_master if isinstance(port, str)}
        if isinstance(raw_master, list)
        else set()
    )
    if master_ports and any(edge.target_port for edge in incoming_edges):
        src0_ports = {edge.target_port for edge in edges_by_src[sources[0]] if edge.target_port}
        src1_ports = {edge.target_port for edge in edges_by_src[sources[1]] if edge.target_port}
        src0_exclusive_master = bool((src0_ports - src1_ports) & master_ports)
        src1_exclusive_master = bool((src1_ports - src0_ports) & master_ports)
        if src0_exclusive_master != src1_exclusive_master:
            master_src, detail_src = (
                (sources[0], sources[1]) if src0_exclusive_master else (sources[1], sources[0])
            )
        else:
            src0_master = bool(src0_ports & master_ports)
            src1_master = bool(src1_ports & master_ports)
            if src0_master == src1_master:
                return None
            master_src, detail_src = (
                (sources[0], sources[1]) if src0_master else (sources[1], sources[0])
            )
        master_keys: list[str] = []
        detail_keys: list[str] = []
        for lhs, rhs in key_pairs:
            if lhs == rhs or (lhs in master_ports and rhs not in master_ports):
                master_keys.append(lhs)
                detail_keys.append(rhs)
            elif rhs in master_ports and lhs not in master_ports:
                master_keys.append(rhs)
                detail_keys.append(lhs)
            else:
                return None
    else:
        master_src, detail_src = sources[0], sources[1]
        master_keys = [lhs for lhs, _ in key_pairs]
        detail_keys = [rhs for _, rhs in key_pairs]
    if swap_sides:
        return (
            detail_src,
            master_src,
            detail_keys,
            master_keys,
            py_how,
            m_kind,
            edges_by_src[detail_src],
            edges_by_src[master_src],
        )
    return (
        master_src,
        detail_src,
        master_keys,
        detail_keys,
        py_how,
        m_kind,
        edges_by_src[master_src],
        edges_by_src[detail_src],
    )
