"""Alteryx configuration parsing, expression translation, and selection helpers.

Shared by the Alteryx compiler (``compilers/alteryx.py``) and its per-tool emitters
(``emitters/alteryx_operations.py``).
"""

import functools
import json
import re
from typing import Literal
from xml.etree.ElementTree import Element

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from etl_migration_core.sources.alteryx.graph import GraphNode, WorkflowParseError
from etl_target_fabric.compilers.expr_ast import ALTERYX, translate_expression_ast
from etl_target_fabric.compilers.expr_dialects import NO_MATCH, translate_alteryx_shape
from etl_target_fabric.compilers.m_emit import m_pair_list
from etl_target_fabric.compilers.m_literals import m_string
from etl_target_fabric.compilers.py_emit import pyspark_rename_chain

Target = Literal["notebook", "dataflow", "pipeline"]


def fromstring(xml_text: str) -> Element:
    """Parse an XML configuration fragment with defusedxml protections enabled."""
    try:
        return ElementTree.fromstring(
            xml_text,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
    except (ElementTree.ParseError, DefusedXmlException) as error:
        raise WorkflowParseError("Invalid or unsafe XML configuration fragment") from error


def apply_pyspark_renames(expr: str, renames: dict[str, str]) -> str:
    effective = {old: new for old, new in renames.items() if old != new}
    if not effective:
        return expr
    return pyspark_rename_chain(
        expr,
        list(effective.items()),
        staged=bool(set(effective.values()) & set(effective)),
        rename_tmp_prefix="__sel_tmp_",
    )


def apply_m_renames(
    m_expr: str, renames: dict[str, str], *, ignore_missing: bool
) -> str:
    effective = {old: new for old, new in renames.items() if old != new}
    if not effective:
        return m_expr
    suffix = ", MissingField.Ignore" if ignore_missing else ""
    conflict = bool(set(effective.values()) & set(effective))
    if not conflict:
        pairs = m_pair_list(effective.items())
        return f"Table.RenameColumns({m_expr}, {{{pairs}}}{suffix})"
    staged = [
        (old_name, f"__sel_tmp_{idx}", new_name)
        for idx, (old_name, new_name) in enumerate(effective.items(), start=1)
    ]
    phase1 = m_pair_list((old_name, tmp_name) for old_name, tmp_name, _ in staged)
    phase2 = m_pair_list((tmp_name, new_name) for _, tmp_name, new_name in staged)
    step1 = f"Table.RenameColumns({m_expr}, {{{phase1}}}{suffix})"
    return f"Table.RenameColumns({step1}, {{{phase2}}}{suffix})"


def join_selection_expression(
    fields: Element, source: str, target: Target
) -> str | None:
    if len(fields) == 0:
        return None
    names: list[str] = []
    selected_parts: list[str] = []
    renames: dict[str, str] = {}
    wildcard = False
    allowed_attributes = {"field", "selected", "rename", "input"}
    for field in fields:
        name = field.get("field", "")
        if (
            not name
            or set(field.attrib) - allowed_attributes
            or field.get("selected") not in {"True", "False"}
            or (name.startswith("*") and name != "*Unknown")
            or field.get("input", "") not in {"", "Left_", "Right_"}
        ):
            return None
        if field.get("input") == "Left_" and name.startswith("Left_"):
            name = name.removeprefix("Left_")
        if name == "*Unknown":
            if wildcard or field.get("rename"):
                return None
            wildcard = field.get("selected") == "True"
            if wildcard:
                selected_parts.append("*")
            continue
        if name in names:
            return None
        names.append(name)
        if field.get("selected") == "True":
            selected_parts.append(name)
            rename = field.get("rename", "")
            if rename and rename != name:
                renames[name] = rename
    if not selected_parts:
        return None
    if target == "notebook":
        if not wildcard:
            columns = repr(selected_parts)
        else:
            parts = [
                f"[column for column in {source}.columns if column not in {names!r}]"
                if part == "*"
                else repr([part])
                for part in selected_parts
            ]
            columns = " + ".join(parts)
        if renames:
            return (
                f"{source}.select(*[F.col('`' + column.replace('`', '``') + '`').alias("
                f"{renames!r}.get(column, column)) for column in ({columns})])"
            )
        return f"{source}.select(*({columns}))"
    quoted_names = ", ".join(m_string(name) for name in names)
    if wildcard:
        parts = [
            f"List.Difference(Table.ColumnNames({source}), {{{quoted_names}}})"
            if part == "*"
            else "{" + m_string(part) + "}"
            for part in selected_parts
        ]
        columns = "List.Combine({" + ", ".join(parts) + "})"
    else:
        columns = "{" + ", ".join(m_string(part) for part in selected_parts) + "}"
    expression = f"Table.SelectColumns({source}, {columns})"
    if renames:
        pairs = m_pair_list(renames.items())
        expression = f"Table.RenameColumns({expression}, {{{pairs}}})"
    return expression


_CACHED_CONFIGURATION_LIMIT = 64 * 1024


def _parse_scalars(xml_text: str) -> tuple[str, str]:
    element = fromstring(xml_text)
    return (
        (element.text or element.get("value", "") or "").strip(),
        (element.get("field", "") or element.text or "").strip(),
    )


_cached_scalars = functools.lru_cache(maxsize=1024)(_parse_scalars)


def _configuration_scalars(node: GraphNode, key: str) -> tuple[str, str]:
    """Return a tool setting's ``(text or value, field or text)``.

    Compilation reads the same settings repeatedly (support checks, then emission for
    each target); parsing is cached by the setting's XML text. Oversized fragments are
    parsed every time so untrusted input cannot pin large strings in the cache.
    """
    xml_text = node.configuration.get(key, f"<{key}/>")
    if len(xml_text) > _CACHED_CONFIGURATION_LIMIT:
        return _parse_scalars(xml_text)
    return _cached_scalars(xml_text)


def config_text(node: GraphNode, key: str) -> str:
    return _configuration_scalars(node, key)[0]


def field_text(node: GraphNode, key: str) -> str:
    return _configuration_scalars(node, key)[1]


def int_text(node: GraphNode, key: str) -> int | None:
    value = config_text(node, key)
    return int(value) if re.fullmatch(r"-?[0-9]+", value) else None


def text_input(
    node: GraphNode, diagnostics: list[str]
) -> tuple[list[str], list[list[str | None]]]:
    fields = fromstring(node.configuration.get("Fields", "<Fields/>"))
    names = [field.get("name", "") for field in fields]
    data = fromstring(node.configuration.get("Data", "<Data/>"))
    rows = [[(cell.text if cell.text is not None else None) for cell in row] for row in data]
    if not names or any(not name for name in names):
        diagnostics.append(f"Tool {node.id}: TextInput fields are invalid")
    if any(len(row) != len(names) for row in rows):
        diagnostics.append(f"Tool {node.id}: TextInput row width does not match fields")
    return names, rows


def filter_expression(node: GraphNode) -> str:
    mode = config_text(node, "Mode")
    expression = config_text(node, "Expression")
    if mode != "Simple":
        return expression
    simple = fromstring(node.configuration.get("Simple", "<Simple/>"))
    field = simple.findtext("Field", default="")
    operator = simple.findtext("Operator", default="")
    operand = simple.findtext("Operands/Operand", default="")
    if not field or not operator:
        return ""
    escaped = operand.replace("\\", "\\\\").replace('"', '\\"')
    return f'[{field}] {operator} "{escaped}"'


def translate_expression(expression: str, target: Target) -> str | None:
    """Translate one Alteryx formula expression for ``target``; None when unsupported.

    Shapes come from the shared expression grammar (``expr_dialects``). The field formula
    shape below stays a pattern: it also accepts a stray parenthesis (``[A])``) that the
    grammar rejects.
    """
    expression = ALTERYX.prepare(expression)
    shaped = translate_alteryx_shape(expression, target, translate_expression)
    if shaped is not NO_MATCH:
        return shaped
    formula = re.fullmatch(
        r"(ToNumber\()?(\[[^\]\r\n]+\])\)?(?:\s*([+\-*/])\s*(-?[0-9]+(?:\.[0-9]+)?))?",
        expression,
        re.IGNORECASE,
    )
    if formula:
        conversion, reference, operator, number = formula.groups()
        field = reference[1:-1]
        if target == "notebook":
            value = f"F.col({json.dumps(field)})"
            if conversion:
                value = f"{value}.cast('double')"
        else:
            value = f"Record.Field(_, {m_string(field)})"
            if conversion:
                value = f"Number.From({value})"
        return f"{value} {operator} {number}" if operator and number else value
    if target in ("dataflow", "notebook"):
        return translate_expression_ast(expression, target)
    return None


def m_value(value: str | None) -> str:
    if value is None:
        return "null"
    return m_string(value)


def required_configuration(
    node: GraphNode, key: str, diagnostics: list[str]
) -> str | None:
    """Return required tool XML, or record a scaffold diagnostic when it is absent."""
    value = node.configuration.get(key)
    if not value:
        diagnostics.append(f"Tool {node.id}: missing {key}")
        return None
    return value
