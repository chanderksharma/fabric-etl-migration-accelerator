"""Dialect shape rules over the shared expression AST.

The Alteryx and PowerCenter compilers emit compact code for common expression shapes
(``F.col("A") > 5`` rather than the generic ``((F.col("A")) > (F.lit(5)))``). Each rule
here matches one shape on the parsed AST, including its source spelling, and returns:

* a translation,
* ``None`` when the shape is recognised but must fail closed, or
* :data:`NO_MATCH` so the caller tries the next rule and finally the generic emitters.

Rules recurse through the caller's full ``translate`` function so nested expressions are
handled exactly like top-level ones.
"""

from __future__ import annotations

import dataclasses
import enum
import json
from collections.abc import Callable
from typing import Any, Final, Literal

from etl_target_fabric.compilers.codegen_common import split_top_level_arguments
from etl_target_fabric.compilers.expr_ast import (
    ALTERYX,
    POWERCENTER,
    BinaryExpr,
    CallExpr,
    ColumnRefExpr,
    ConditionalExpr,
    Dialect,
    Expr,
    ExpressionParseError,
    LiteralExpr,
    UnaryExpr,
    parse_dialect_expression,
)
from etl_target_fabric.compilers.m_literals import m_string


class _NoMatch(enum.Enum):
    NO_MATCH = enum.auto()


NO_MATCH: Final = _NoMatch.NO_MATCH
ShapeResult = str | None | Literal[_NoMatch.NO_MATCH]
Translate = Callable[[str, Any], str | None]

_ARITHMETIC = frozenset({"+", "-", "*", "/"})
_COMPARISON = frozenset({"=", "!=", "<", "<=", ">", ">="})
_DIGITS = frozenset("0123456789")
_MAX_COMPARISON_FIELD = 256


# Alteryx text has no backslash escapes, but an argument the generic grammar reads with
# escapes (``"a\"b"``) must not hide the shape around it, so escaped reading is the fallback.
_DIALECTS: dict[str, tuple[Dialect, ...]] = {
    "alteryx": (ALTERYX, dataclasses.replace(ALTERYX, raw_double_quotes=False)),
    "powercenter": (POWERCENTER,),
}


def _parse(text: str, dialect_name: Literal["alteryx", "powercenter"]) -> Expr | None:
    for dialect in _DIALECTS[dialect_name]:
        try:
            node = parse_dialect_expression(text, dialect)
        except (ExpressionParseError, RecursionError):
            continue
        return node if node.span == (0, len(text)) else None
    return None


def _source(text: str, node: Expr) -> str:
    return text[node.span[0] : node.span[1]]


def _numeral(node: Expr) -> str | None:
    """Spelling of an unparenthesised ``-?digits[.digits]`` literal (sign directly attached)."""
    if (
        not isinstance(node, LiteralExpr)
        or node.grouped
        or isinstance(node.value, bool)
        or not isinstance(node.value, (int, float))
    ):
        return None
    raw = node.raw
    if raw.startswith("-") and raw[1:2] not in _DIGITS:
        return None
    return raw


def _quoted(node: Expr, quote: str, *, line_breaks: bool) -> str | None:
    """Unprocessed text of an unparenthesised quoted literal with no inner ``quote``."""
    if not isinstance(node, LiteralExpr) or node.grouped or not isinstance(node.value, str):
        return None
    if not node.raw.startswith(quote):
        return None
    inner = node.raw[1:-1]
    if quote in inner or (not line_breaks and ("\r" in inner or "\n" in inner)):
        return None
    return inner


def _bracketed(node: Expr, *, line_breaks: bool = True) -> str | None:
    if not isinstance(node, ColumnRefExpr) or node.grouped or not node.bracketed:
        return None
    if not line_breaks and ("\r" in node.name or "\n" in node.name):
        return None
    return node.name


def _identifier(node: Expr) -> str | None:
    """A bare ``[A-Za-z_][A-Za-z0-9_]*`` name; NULL/TRUE/FALSE count as names here."""
    if isinstance(node, ColumnRefExpr) and not node.bracketed and not node.grouped:
        return node.name
    if (
        isinstance(node, LiteralExpr)
        and not node.grouped
        and (node.value is None or isinstance(node.value, bool))
    ):
        return node.raw
    return None


def _call(node: Expr, name: str, arity: int) -> CallExpr | None:
    """An unparenthesised call whose ``(`` directly follows the function name."""
    if (
        isinstance(node, CallExpr)
        and node.name == name
        and len(node.args) == arity
        and not node.grouped
        and node.paren_span[0] == node.name_span[1]
    ):
        return node
    return None


def _tight_call(text: str, node: Expr, name: str) -> str | None:
    """Field of ``Name([field])`` spelled with no whitespace anywhere."""
    call = _call(node, name, 1)
    if call is None:
        return None
    field = _bracketed(call.args[0])
    if field is None or _source(text, call) != f"{text[slice(*call.name_span)]}([{field}])":
        return None
    return field


def _chain(node: Expr, operator: str) -> list[Expr]:
    """Operands of an unparenthesised left-associative ``operator`` chain."""
    operands: list[Expr] = []
    while isinstance(node, BinaryExpr) and node.operator == operator and not node.grouped:
        operands.append(node.right)
        node = node.left
    operands.append(node)
    operands.reverse()
    return operands


def _comparison(text: str, node: Expr) -> tuple[BinaryExpr, str] | None:
    """An unparenthesised comparison and its operator spelling (``<>`` is not a shape)."""
    if not isinstance(node, BinaryExpr) or node.grouped or node.operator not in _COMPARISON:
        return None
    spelling = text[slice(*node.op_span)]
    return (node, spelling) if spelling != "<>" else None


def _py_comparison(operator: str) -> str:
    return "==" if operator == "=" else operator


def _m_comparison(operator: str) -> str:
    return "<>" if operator == "!=" else operator


# --------------------------------------------------------------------------- Alteryx


def translate_alteryx_shape(text: str, target: str, translate: Translate) -> ShapeResult:
    """Apply the Alteryx shape rules to entity-decoded, stripped formula text."""
    node = _parse(text, "alteryx")
    if node is None:
        return NO_MATCH
    notebook = target == "notebook"
    for rule in _ALTERYX_RULES:
        result = rule(text, node, notebook, target, translate)
        if result is not NO_MATCH:
            return result
    return NO_MATCH


def _ayx_numeral(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    numeral = _numeral(node)
    if numeral is None:
        return NO_MATCH
    return f"F.lit({numeral})" if notebook else numeral


def _ayx_text(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    value = _quoted(node, '"', line_breaks=False)
    if value is None:
        return NO_MATCH
    return f"F.lit({json.dumps(value)})" if notebook else m_string(value)


def _ayx_iif(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    if (
        not isinstance(node, ConditionalExpr)
        or node.grouped
        or node.paren_span[0] != node.name_span[1]
    ):
        return NO_MATCH
    parts = (node.condition, node.when_true, node.when_false)
    # Only when a quote-aware comma split finds the same three arguments (names with
    # commas, quotes, or parentheses fall through to the generic emitters).
    arguments, _balanced = split_top_level_arguments(text[node.paren_span[0] + 1 : -1])
    if arguments != [_source(text, part) for part in parts]:
        return NO_MATCH
    condition, when_true, when_false = (translate(argument, target) for argument in arguments)
    if not (condition and when_true and when_false):
        return NO_MATCH
    if notebook:
        return f"F.when({condition}, {when_true}).otherwise({when_false})"
    return f"if {condition} then {when_true} else {when_false}"


def _ayx_null_or(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    operands = _chain(node, "or")
    if len(operands) < 2:
        return NO_MATCH
    field = _tight_call(text, operands[0], "ISNULL")
    remainder = text[operands[1].span[0] :]
    separator = text[operands[0].span[1] : operands[1].span[0]]
    if (
        field is None
        or not separator[:1].isspace()
        or not separator[-1:].isspace()
        or "\n" in remainder
    ):
        return NO_MATCH
    translated = translate(remainder, target)
    if translated is None:
        return None
    if notebook:
        return f"F.col({json.dumps(field)}).isNull() | ({translated})"
    return f"Record.Field(_, {m_string(field)}) = null or ({translated})"


def _ayx_uppercase(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    field = _tight_call(text, node, "UPPERCASE")
    if field is None:
        return NO_MATCH
    if notebook:
        return f"F.upper(F.col({json.dumps(field)}))"
    return f"Text.Upper(Text.From(Record.Field(_, {m_string(field)})))"


def _ayx_concatenation(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    operands = _chain(node, "+")
    if len(operands) != 5:
        return NO_MATCH
    first, second, third = (_bracketed(operands[index]) for index in (0, 2, 4))
    separator_one = _quoted(operands[1], '"', line_breaks=True)
    separator_two = _quoted(operands[3], '"', line_breaks=True)
    if (
        first is None
        or second is None
        or third is None
        or separator_one is None
        or separator_two is None
    ):
        return NO_MATCH
    if separator_one != separator_two:
        return None
    if notebook:
        return (
            f"F.concat_ws({json.dumps(separator_one)}, "
            f"F.col({json.dumps(first)}), F.col({json.dumps(second)}), "
            f"F.col({json.dumps(third)}))"
        )
    return (
        f"Text.Combine({{Text.From(Record.Field(_, {m_string(first)})), "
        f"Text.From(Record.Field(_, {m_string(second)})), "
        f"Text.From(Record.Field(_, {m_string(third)}))}}, "
        f"{m_string(separator_one)})"
    )


def _ayx_converted_arithmetic(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    if not isinstance(node, BinaryExpr) or node.grouped or node.operator not in _ARITHMETIC:
        return NO_MATCH
    left = _tight_call(text, node.left, "TONUMBER")
    right = _tight_call(text, node.right, "TONUMBER")
    if left is None or right is None:
        return NO_MATCH
    operator = node.operator
    if notebook:
        return (
            f"F.col({json.dumps(left)}).cast('double') {operator} "
            f"F.col({json.dumps(right)}).cast('double')"
        )
    return (
        f"Number.From(Record.Field(_, {m_string(left)})) {operator} "
        f"Number.From(Record.Field(_, {m_string(right)}))"
    )


def _ayx_tax_arithmetic(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    """``[Amount] * (1 + ToNumber([Rate]))`` with no space inside the parentheses."""
    if not isinstance(node, BinaryExpr) or node.grouped or node.operator != "*":
        return NO_MATCH
    amount_field = _bracketed(node.left)
    factor = node.right
    if (
        amount_field is None
        or not isinstance(factor, BinaryExpr)
        or not factor.grouped
        or factor.operator != "+"
        or not isinstance(factor.left, LiteralExpr)
        or factor.left.grouped
        or factor.left.raw != "1"
        or factor.left.span[0] != factor.span[0] + 1
        or factor.right.span[1] != factor.span[1] - 1
    ):
        return NO_MATCH
    rate_field = _tight_call(text, factor.right, "TONUMBER")
    if rate_field is None:
        return NO_MATCH
    if notebook:
        return (
            f"F.col({json.dumps(amount_field)}) * "
            f"(F.lit(1) + F.col({json.dumps(rate_field)}).cast('double'))"
        )
    return (
        f"Record.Field(_, {m_string(amount_field)}) * "
        f"(1 + Number.From(Record.Field(_, {m_string(rate_field)})))"
    )


def _ayx_converted_comparison(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    comparison = _comparison(text, node)
    if comparison is None:
        return NO_MATCH
    binary, operator = comparison
    field = _tight_call(text, binary.left, "TONUMBER")
    value = _numeral(binary.right)
    if field is None or value is None:
        return NO_MATCH
    if notebook:
        return f"F.col({json.dumps(field)}).cast('double') {_py_comparison(operator)} {value}"
    return f"Number.From(Record.Field(_, {m_string(field)})) {_m_comparison(operator)} {value}"


def _ayx_conditional(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    """``IIF([f] op n,"a", "b")`` whose names defeat the comma split of :func:`_ayx_iif`."""
    if (
        not isinstance(node, ConditionalExpr)
        or node.grouped
        or node.paren_span[0] != node.name_span[1]
    ):
        return NO_MATCH
    comparison = _comparison(text, node.condition)
    true_value = _quoted(node.when_true, '"', line_breaks=False)
    false_value = _quoted(node.when_false, '"', line_breaks=False)
    if (
        comparison is None
        or true_value is None
        or false_value is None
        or _bracketed(comparison[0].left, line_breaks=False) is None
        or _numeral(comparison[0].right) is None
        or node.condition.span[0] != node.paren_span[0] + 1
        or text[node.condition.span[1]] != ","
        or text[node.when_true.span[1]] != ","
        or node.when_false.span[1] != node.paren_span[1] - 1
    ):
        return NO_MATCH
    condition = translate(_source(text, node.condition), target)
    if condition is None:
        return None
    if notebook:
        return (
            f"F.when({condition}, F.lit({json.dumps(true_value)}))."
            f"otherwise(F.lit({json.dumps(false_value)}))"
        )
    return f"if {condition} then {m_string(true_value)} else {m_string(false_value)}"


def _ayx_field_arithmetic(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    if not isinstance(node, BinaryExpr) or node.grouped or node.operator not in _ARITHMETIC:
        return NO_MATCH
    left = _bracketed(node.left, line_breaks=False)
    right = _bracketed(node.right, line_breaks=False)
    if left is None or right is None:
        return NO_MATCH
    operator = node.operator
    if notebook:
        return f"F.col({json.dumps(left)}) {operator} F.col({json.dumps(right)})"
    return f"Record.Field(_, {m_string(left)}) {operator} Record.Field(_, {m_string(right)})"


def _ayx_comparison(
    text: str, node: Expr, notebook: bool, target: str, translate: Translate
) -> ShapeResult:
    comparison = _comparison(text, node)
    if comparison is None:
        return NO_MATCH
    binary, operator = comparison
    field = _bracketed(binary.left, line_breaks=False)
    quoted = _quoted(binary.right, '"', line_breaks=False)
    number = _numeral(binary.right)
    if field is None or (quoted is None and number is None):
        return NO_MATCH
    if len(field) > _MAX_COMPARISON_FIELD:
        return None
    if notebook:
        value = json.dumps(quoted) if quoted is not None else number
        return f"F.col({json.dumps(field)}) {_py_comparison(operator)} {value}"
    value = m_string(quoted) if quoted is not None else number
    return f"Record.Field(_, {m_string(field)}) {_m_comparison(operator)} {value}"


_AlteryxRule = Callable[[str, Expr, bool, str, Translate], ShapeResult]
_ALTERYX_RULES: tuple[_AlteryxRule, ...] = (
    _ayx_numeral,
    _ayx_text,
    _ayx_iif,
    _ayx_null_or,
    _ayx_uppercase,
    _ayx_concatenation,
    _ayx_converted_arithmetic,
    _ayx_tax_arithmetic,
    _ayx_converted_comparison,
    _ayx_conditional,
    _ayx_field_arithmetic,
    _ayx_comparison,
)


# --------------------------------------------------------------------------- PowerCenter


def translate_powercenter_shape(text: str, target: str) -> ShapeResult:
    """Apply the PowerCenter expression shape rules to stripped port-expression text."""
    node = _parse(text, "powercenter")
    if node is None:
        return NO_MATCH
    dataflow = target == "dataflow"
    for rule in _POWERCENTER_RULES:
        result = rule(text, node, dataflow)
        if result is not NO_MATCH:
            return result
    return NO_MATCH


def translate_powercenter_condition_shape(text: str, target: str) -> ShapeResult:
    """``NOT(ISNULL(field))`` and ``ISNULL(field)`` conditions."""
    node = _parse(text, "powercenter")
    if node is None:
        return NO_MATCH
    dataflow = target == "dataflow"
    if (
        isinstance(node, UnaryExpr)
        and node.operator == "not"
        and not node.grouped
        and node.operand.span[0] == node.op_span[1]
    ):
        negated = node.operand
        if (
            isinstance(negated, CallExpr)
            and negated.name == "ISNULL"
            and len(negated.args) == 1
            and negated.grouped
            and negated.paren_span[0] == negated.name_span[1]
            and not text[negated.span[0] + 1 : negated.name_span[0]].strip()
            and not text[negated.paren_span[1] : negated.span[1] - 1].strip()
        ):
            field = _identifier(negated.args[0])
            if field is not None:
                if dataflow:
                    return f'Record.Field(_, "{field}") <> null'
                return f'F.col("{field}").isNotNull()'
    call = _call(node, "ISNULL", 1)
    field = _identifier(call.args[0]) if call is not None else None
    if field is None:
        return NO_MATCH
    if dataflow:
        return f'Record.Field(_, "{field}") = null'
    return f'F.col("{field}").isNull()'


def powercenter_trimmed_field(text: str) -> str | None:
    """Field of ``LTRIM(RTRIM(field))`` or ``RTRIM(LTRIM(field))``."""
    node = _parse(text.strip(), "powercenter")
    return _trimmed(node) if node is not None else None


def _trimmed(node: Expr) -> str | None:
    for outer, inner in (("LTRIM", "RTRIM"), ("RTRIM", "LTRIM")):
        call = _call(node, outer, 1)
        nested = _call(call.args[0], inner, 1) if call is not None else None
        if nested is not None:
            return _identifier(nested.args[0])
    return None


def _pc_sysdate(text: str, node: Expr, dataflow: bool) -> ShapeResult:
    if (
        not isinstance(node, ColumnRefExpr)
        or node.bracketed
        or node.grouped
        or node.name.casefold() != "sysdate"
    ):
        return NO_MATCH
    return "DateTime.LocalNow()" if dataflow else "F.current_timestamp()"


def _pc_text(text: str, node: Expr, dataflow: bool) -> ShapeResult:
    for quote in ("'", '"'):
        value = _quoted(node, quote, line_breaks=True)
        if value is not None:
            return m_string(value) if dataflow else f"F.lit({json.dumps(value)})"
    return NO_MATCH


def _pc_numeral(text: str, node: Expr, dataflow: bool) -> ShapeResult:
    numeral = _numeral(node)
    if numeral is None:
        return NO_MATCH
    return numeral if dataflow else f"F.lit({numeral})"


def _pc_null(text: str, node: Expr, dataflow: bool) -> ShapeResult:
    if not isinstance(node, LiteralExpr) or node.grouped or node.value is not None:
        return NO_MATCH
    return "null" if dataflow else "F.lit(None)"


def _instr(node: Expr, delimiter: str, start: str, occurrence: str) -> str | None:
    """Field of ``INSTR(field, '<delimiter>', <start>, <occurrence>)``."""
    call = _call(node, "INSTR", 4)
    if call is None:
        return None
    field, quoted, *numbers = call.args
    literal = quoted if isinstance(quoted, LiteralExpr) and not quoted.grouped else None
    if (
        literal is None
        or literal.raw != f"'{delimiter}'"
        or [_numeral(number) for number in numbers] != [start, occurrence]
    ):
        return None
    return _identifier(field)


def _offset_by_one(node: Expr, operator: str) -> BinaryExpr | None:
    """``<expr> <operator> 1``."""
    if (
        isinstance(node, BinaryExpr)
        and not node.grouped
        and node.operator == operator
        and _numeral(node.right) == "1"
    ):
        return node
    return None


def _pc_substring(text: str, node: Expr, dataflow: bool) -> ShapeResult:
    """Basename, file-date, and path-segment ``SUBSTR``/``INSTR`` idioms over one field."""
    call = _call(node, "SUBSTR", 2) or _call(node, "SUBSTR", 3)
    if call is None:
        return NO_MATCH
    field = _identifier(call.args[0])
    start = _offset_by_one(call.args[1], "+")
    if field is None or start is None:
        return NO_MATCH
    if len(call.args) == 2:
        if _instr(start.left, "/", "-1", "1") != field:
            return NO_MATCH
        if dataflow:
            return f'List.Last(Text.Split(Text.From(Record.Field(_, "{field}")), "/"))'
        return f'F.element_at(F.split(F.col("{field}"), "/"), -1)'
    length = _offset_by_one(call.args[2], "-")
    if length is None:
        return NO_MATCH
    span = length.left
    if not isinstance(span, BinaryExpr) or span.grouped or span.operator != "-":
        return NO_MATCH
    file_date = (
        _instr(start.left, "_", "-1", "1"),
        _instr(span.left, ".", "1", "1"),
        _instr(span.right, "_", "-1", "1"),
    )
    if file_date == (field, field, field):
        if dataflow:
            return (
                "Text.BeforeDelimiter(List.Last(Text.Split("
                f'Text.From(Record.Field(_, "{field}")), "_")), ".")'
            )
        return f'F.split(F.element_at(F.split(F.col("{field}"), "_"), -1), "\\\\.").getItem(0)'
    path_segment = (
        _instr(start.left, "/", "-1", "3"),
        _instr(span.left, "/", "-1", "2"),
        _instr(span.right, "/", "-1", "3"),
    )
    if path_segment == (field, field, field):
        if dataflow:
            return (
                "let Segments = Text.Split("
                f'Text.From(Record.Field(_, "{field}")), "/") '
                "in Segments{List.Count(Segments) - 3}"
            )
        return f'F.element_at(F.split(F.col("{field}"), "/"), -3)'
    return NO_MATCH


def _pc_trimmed(text: str, node: Expr, dataflow: bool) -> ShapeResult:
    field = _trimmed(node)
    if field is None:
        return NO_MATCH
    if dataflow:
        return f'Text.Trim(Text.From(Record.Field(_, "{field}")))'
    return f'F.trim(F.col("{field}"))'


def _pc_identifier(text: str, node: Expr, dataflow: bool) -> ShapeResult:
    # NULL is a literal handled by _pc_null; TRUE/FALSE are read as field names.
    name = _identifier(node)
    if name is None or (isinstance(node, LiteralExpr) and node.value is None):
        return NO_MATCH
    return f'Record.Field(_, "{name}")' if dataflow else f'F.col("{name}")'


_PowerCenterRule = Callable[[str, Expr, bool], ShapeResult]
_POWERCENTER_RULES: tuple[_PowerCenterRule, ...] = (
    _pc_sysdate,
    _pc_text,
    _pc_numeral,
    _pc_null,
    _pc_substring,
    _pc_trimmed,
    _pc_identifier,
)
