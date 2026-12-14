"""Deterministic, fail-closed Expression AST shared by Fabric compilers.

One grammar serves every source dialect. A :class:`Dialect` front-end decides how source
text is decoded (XML entities), which functions it may call, and whether lenient tokens
are accepted. Parsing is recursive descent (no ``eval``, no backtracking regex); the
function catalog maps each supported function to its Power Query M and PySpark emitters.

Lenient dialects feed only the dialect shape rules (``expr_dialects``). They also accept
input outside the generic grammar (unescaped quoted text, bracketed names containing ``[``
or line breaks, numerals too large for a float, ``NOT`` used as a field name) so those
rules keep their established output. Generic translation always parses with the strict
:data:`GENERIC` dialect, and the generic emitters reject every lenient node.

Every node records its source ``span`` (including grouping parentheses), whether it was
parenthesised, and its source spelling, so shape rules can check spelling as well as
structure.
"""

from __future__ import annotations

import dataclasses
import html
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from etl_target_fabric.compilers.m_literals import m_string

TargetDialect = Literal["dataflow", "notebook"]
Span = tuple[int, int]
MAX_EXPRESSION_CHARS = 4096
MAX_AST_DEPTH = 32
# Bounds emitted nesting so PySpark output stays under CPython's 200-level parenthesis limit.
MAX_TREE_DEPTH = 64
_NO_SPAN: Span = (0, 0)


class ExpressionParseError(ValueError):
    """Raised when an expression lies outside the supported deterministic grammar."""


@dataclass(frozen=True, slots=True)
class LiteralExpr:
    value: str | int | float | bool | None
    span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)
    grouped: bool = field(default=False, compare=False, repr=False, kw_only=True)
    # Exact source spelling: quotes for text, the sign for folded negative numbers.
    raw: str = field(default="", compare=False, repr=False, kw_only=True)
    lenient: bool = field(default=False, compare=False, repr=False, kw_only=True)


@dataclass(frozen=True, slots=True)
class ColumnRefExpr:
    name: str
    span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)
    grouped: bool = field(default=False, compare=False, repr=False, kw_only=True)
    raw: str = field(default="", compare=False, repr=False, kw_only=True)
    bracketed: bool = field(default=False, compare=False, repr=False, kw_only=True)
    lenient: bool = field(default=False, compare=False, repr=False, kw_only=True)


@dataclass(frozen=True, slots=True)
class UnaryExpr:
    operator: Literal["not", "-"]
    operand: Expr
    span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)
    grouped: bool = field(default=False, compare=False, repr=False, kw_only=True)
    op_span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)


@dataclass(frozen=True, slots=True)
class BinaryExpr:
    operator: Literal["=", "!=", "<", "<=", ">", ">=", "+", "-", "*", "/", "and", "or"]
    left: Expr
    right: Expr
    span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)
    grouped: bool = field(default=False, compare=False, repr=False, kw_only=True)
    op_span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)


@dataclass(frozen=True, slots=True)
class CallExpr:
    name: str
    args: tuple[Expr, ...]
    span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)
    grouped: bool = field(default=False, compare=False, repr=False, kw_only=True)
    name_span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)
    paren_span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)


@dataclass(frozen=True, slots=True)
class ConditionalExpr:
    condition: Expr
    when_true: Expr
    when_false: Expr
    span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)
    grouped: bool = field(default=False, compare=False, repr=False, kw_only=True)
    name_span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)
    paren_span: Span = field(default=_NO_SPAN, compare=False, repr=False, kw_only=True)


Expr = LiteralExpr | ColumnRefExpr | UnaryExpr | BinaryExpr | CallExpr | ConditionalExpr


# --------------------------------------------------------------------------- function catalog


@dataclass(frozen=True, slots=True)
class FunctionSpec:
    """How one source function emits Power Query M and PySpark."""

    min_args: int
    max_args: int | None
    m: Callable[[tuple[Expr, ...]], str]
    pyspark: Callable[[tuple[Expr, ...]], str]
    text_result: bool = False


def _unary(m_template: str, pyspark_template: str, *, text: bool = False) -> FunctionSpec:
    return FunctionSpec(
        1,
        1,
        lambda args: m_template.format(emit_m(args[0])),
        lambda args: pyspark_template.format(emit_pyspark(args[0])),
        text,
    )


def _round_pyspark(args: tuple[Expr, ...]) -> str:
    scale = args[1]
    if isinstance(scale, LiteralExpr) and isinstance(scale.value, int):
        return f"F.round({emit_pyspark(args[0])}, {scale.value})"
    raise ExpressionParseError("ROUND scale must be an integer literal in PySpark")


def _coalesce_m(args: tuple[Expr, ...]) -> str:
    result = emit_m(args[-1])
    for arg in reversed(args[:-1]):
        result = f"({emit_m(arg)} ?? {result})"
    return result


_UPPER = _unary("Text.Upper(Text.From({}))", "F.upper({})", text=True)
_LOWER = _unary("Text.Lower(Text.From({}))", "F.lower({})", text=True)
_LENGTH = _unary("Text.Length(Text.From({}))", "F.length({})")

FUNCTION_CATALOG: dict[str, FunctionSpec] = {
    "ISNULL": _unary("({} = null)", "({}).isNull()"),
    "UPPER": _UPPER,
    "UPPERCASE": _UPPER,
    "LOWER": _LOWER,
    "LOWERCASE": _LOWER,
    "TRIM": _unary("Text.Trim(Text.From({}))", "F.trim({})", text=True),
    "LTRIM": _unary("Text.TrimStart(Text.From({}))", "F.ltrim({})", text=True),
    "RTRIM": _unary("Text.TrimEnd(Text.From({}))", "F.rtrim({})", text=True),
    "TONUMBER": _unary("Number.From({})", "({}).cast('double')"),
    "TOSTRING": _unary("Text.From({})", "({}).cast('string')", text=True),
    "LENGTH": _LENGTH,
    "LEN": _LENGTH,
    "ABS": _unary("Number.Abs({})", "F.abs({})"),
    "ROUND": FunctionSpec(
        2,
        2,
        lambda args: f"Number.Round({emit_m(args[0])}, {emit_m(args[1])})",
        _round_pyspark,
    ),
    "COALESCE": FunctionSpec(
        2,
        None,
        _coalesce_m,
        lambda args: f"F.coalesce({', '.join(emit_pyspark(arg) for arg in args)})",
    ),
}


# --------------------------------------------------------------------------- dialect front-ends


@dataclass(frozen=True, slots=True)
class Dialect:
    """Source-language front-end settings for the shared grammar."""

    name: str
    functions: frozenset[str]
    # html.unescape passes applied to stripped source text before tokenizing.
    entity_passes: int = 1
    lenient: bool = False
    # Read "..." without backslash escapes, as Alteryx does.
    raw_double_quotes: bool = False

    def prepare(self, source: str) -> str:
        """Strip and entity-decode source text; the one place a dialect decodes entities."""
        return decode_entities(source.strip(), self.entity_passes)


_GENERIC_FUNCTIONS = frozenset({*FUNCTION_CATALOG, "IIF"})
GENERIC = Dialect("generic", _GENERIC_FUNCTIONS)
# Alteryx stores formulas XML-escaped inside XML, so text can arrive entity-encoded twice.
ALTERYX = Dialect(
    "alteryx", _GENERIC_FUNCTIONS, entity_passes=2, lenient=True, raw_double_quotes=True
)
# PowerCenter shapes only: SUBSTR/INSTR have no generic emitter.
POWERCENTER = Dialect(
    "powercenter", _GENERIC_FUNCTIONS | {"SUBSTR", "INSTR"}, entity_passes=0, lenient=True
)


def decode_entities(text: str, passes: int = 1) -> str:
    for _ in range(passes):
        text = html.unescape(text)
    return text


# --------------------------------------------------------------------------- tokenizer

TokenKind = Literal["NUMBER", "STRING", "COLUMN", "IDENT", "OP", "LPAREN", "RPAREN", "COMMA", "EOF"]


@dataclass(frozen=True, slots=True)
class _Token:
    kind: TokenKind
    value: str
    start: int
    end: int
    lenient: bool = False


_NUMBER = r"(?P<NUMBER>[0-9]+(?:\.[0-9]+)?)"
_DSTRING = r'(?P<DSTRING>"(?:[^"\\\r\n]|\\.)*")'
_RAW_DSTRING = r'(?P<RAWDSTRING>"[^"]*")'
_STRICT_REST = (
    r"(?P<SSTRING>'(?:[^'\\\r\n]|''|\\.)*')",
    r"(?P<COLUMN>\[[^\[\]\r\n]+\])",
    r"(?P<OP><=|>=|!=|<>|=|<|>|\+|-|\*|/)",
    r"(?P<LPAREN>\()",
    r"(?P<RPAREN>\))",
    r"(?P<COMMA>,)",
    r"(?P<IDENT>[A-Za-z_][A-Za-z0-9_]*)",
)
# Lenient alternatives come last: they apply only where every strict alternative fails.
_LENIENT_REST = (r"(?P<RAWSSTRING>'[^']*')", r"(?P<RAWCOLUMN>\[[^\]]+\])")


def _token_spec(*, lenient: bool, raw_double_quotes: bool) -> re.Pattern[str]:
    alternatives: tuple[str, ...]
    if raw_double_quotes:
        alternatives = (_NUMBER, _RAW_DSTRING, *_STRICT_REST, *_LENIENT_REST)
    elif lenient:
        alternatives = (_NUMBER, _DSTRING, *_STRICT_REST, _RAW_DSTRING, *_LENIENT_REST)
    else:
        alternatives = (_NUMBER, _DSTRING, *_STRICT_REST)
    return re.compile(r"\s*(?:" + "|".join(alternatives) + ")")


_TOKEN_SPECS = {
    (lenient, raw): _token_spec(lenient=lenient, raw_double_quotes=raw)
    for lenient in (False, True)
    for raw in (False, True)
}


def _token(kind: str, raw: str, start: int, end: int) -> _Token:
    if kind == "DSTRING":
        return _Token("STRING", raw[1:-1].replace('\\"', '"').replace("\\\\", "\\"), start, end)
    if kind == "SSTRING":
        inner = raw[1:-1].replace("''", "'").replace("\\'", "'").replace("\\\\", "\\")
        return _Token("STRING", inner, start, end)
    if kind in {"RAWDSTRING", "RAWSSTRING"}:
        return _Token("STRING", raw[1:-1], start, end, lenient=True)
    if kind in {"COLUMN", "RAWCOLUMN"}:
        return _Token("COLUMN", raw[1:-1], start, end, lenient=kind == "RAWCOLUMN")
    if kind == "OP":
        return _Token("OP", "!=" if raw == "<>" else raw, start, end)
    return _Token(kind, raw, start, end)  # type: ignore[arg-type]


def _tokenize(text: str, dialect: Dialect) -> list[_Token]:
    if not text or len(text) > MAX_EXPRESSION_CHARS:
        raise ExpressionParseError("Expression is empty or exceeds maximum length")
    spec = _TOKEN_SPECS[dialect.lenient, dialect.raw_double_quotes]
    tokens: list[_Token] = []
    position = 0
    length = len(text)
    while position < length:
        match = spec.match(text, position)
        if match is None or match.end() == position:
            raise ExpressionParseError(f"Unexpected token near offset {position}")
        position = match.end()
        kind = match.lastgroup or ""
        tokens.append(_token(kind, match.group(kind), match.start(kind), position))
    tokens.append(_Token("EOF", "", length, length))
    return tokens


def split_powercenter_conjunction(text: str) -> list[str]:
    """Return operands of a top-level AND chain, or no split for other expressions."""
    try:
        tokens = _tokenize(text, POWERCENTER)
    except ExpressionParseError:
        return []

    depth = 0
    start = 0
    operands: list[str] = []
    for token in tokens:
        if token.kind == "LPAREN":
            depth += 1
        elif token.kind == "RPAREN":
            depth -= 1
            if depth < 0:
                return []
        elif depth == 0 and token.kind == "IDENT":
            keyword = token.value.upper()
            if keyword == "OR":
                return []
            if keyword == "AND" and 0 < token.start < token.end < len(text):
                operands.append(text[start:token.start].strip())
                start = token.end
    if depth != 0 or not operands:
        return []
    operands.append(text[start:].strip())
    return operands


# --------------------------------------------------------------------------- parser


class _Parser:
    def __init__(self, text: str, tokens: list[_Token], dialect: Dialect) -> None:
        self._text = text
        self._tokens = tokens
        self._dialect = dialect
        self._pos = 0
        self._depth = 0

    def _peek(self) -> _Token:
        return self._tokens[self._pos]

    def _consume(self) -> _Token:
        token = self._tokens[self._pos]
        self._pos += 1
        return token

    def _keyword(self, word: str) -> bool:
        token = self._peek()
        return token.kind == "IDENT" and token.value.upper() == word

    def parse(self) -> Expr:
        expr = self._parse_or()
        if self._peek().kind != "EOF":
            raise ExpressionParseError(f"Unexpected trailing token {self._peek().value!r}")
        return expr

    def _enter(self) -> None:
        self._depth += 1
        if self._depth > MAX_AST_DEPTH:
            raise ExpressionParseError("Expression nesting exceeds limit")

    def _exit(self) -> None:
        self._depth -= 1

    def _binary(self, operator: str, left: Expr, token: _Token, right: Expr) -> BinaryExpr:
        return BinaryExpr(
            operator,  # type: ignore[arg-type]
            left,
            right,
            span=(left.span[0], right.span[1]),
            op_span=(token.start, token.end),
        )

    def _parse_or(self) -> Expr:
        left = self._parse_and()
        while self._keyword("OR"):
            token = self._consume()
            left = self._binary("or", left, token, self._parse_and())
        return left

    def _parse_and(self) -> Expr:
        left = self._parse_not()
        while self._keyword("AND"):
            token = self._consume()
            left = self._binary("and", left, token, self._parse_not())
        return left

    def _parse_not(self) -> Expr:
        if self._keyword("NOT") and not (
            # Lenient dialects read a NOT with no operand as a field name.
            self._dialect.lenient and self._tokens[self._pos + 1].kind in {"RPAREN", "COMMA", "EOF"}
        ):
            token = self._consume()
            self._enter()
            try:
                operand = self._parse_not()
            finally:
                self._exit()
            return UnaryExpr(
                "not",
                operand,
                span=(token.start, operand.span[1]),
                op_span=(token.start, token.end),
            )
        return self._parse_comparison()

    def _parse_comparison(self) -> Expr:
        left = self._parse_additive()
        token = self._peek()
        if token.kind == "OP" and token.value in {"=", "!=", "<", "<=", ">", ">="}:
            self._consume()
            return self._binary(token.value, left, token, self._parse_additive())
        return left

    def _parse_additive(self) -> Expr:
        left = self._parse_multiplicative()
        while self._peek().kind == "OP" and self._peek().value in {"+", "-"}:
            token = self._consume()
            left = self._binary(token.value, left, token, self._parse_multiplicative())
        return left

    def _parse_multiplicative(self) -> Expr:
        left = self._parse_unary()
        while self._peek().kind == "OP" and self._peek().value in {"*", "/"}:
            token = self._consume()
            left = self._binary(token.value, left, token, self._parse_unary())
        return left

    def _parse_unary(self) -> Expr:
        if self._peek().kind == "OP" and self._peek().value == "-":
            token = self._consume()
            self._enter()
            try:
                operand = self._parse_unary()
            finally:
                self._exit()
            span = (token.start, operand.span[1])
            if isinstance(operand, LiteralExpr) and isinstance(operand.value, (int, float)):
                return LiteralExpr(
                    -operand.value,
                    span=span,
                    raw=self._text[span[0] : span[1]],
                    lenient=operand.lenient,
                )
            return UnaryExpr("-", operand, span=span, op_span=(token.start, token.end))
        return self._parse_primary()

    def _parse_primary(self) -> Expr:
        token = self._peek()
        span = (token.start, token.end)
        raw = self._text[token.start : token.end]
        if token.kind == "NUMBER":
            self._consume()
            value: int | float = float(token.value) if "." in token.value else int(token.value)
            lenient = False
            if isinstance(value, float) and not math.isfinite(value):
                if not self._dialect.lenient:
                    raise ExpressionParseError("Numeric literal is out of range")
                lenient = True
            return LiteralExpr(value, span=span, raw=raw, lenient=lenient)
        if token.kind == "STRING":
            self._consume()
            return LiteralExpr(token.value, span=span, raw=raw, lenient=token.lenient)
        if token.kind == "COLUMN":
            self._consume()
            return ColumnRefExpr(
                token.value, span=span, raw=raw, bracketed=True, lenient=token.lenient
            )
        if token.kind == "LPAREN":
            self._consume()
            self._enter()
            try:
                inner = self._parse_or()
            finally:
                self._exit()
            if self._peek().kind != "RPAREN":
                raise ExpressionParseError("Unclosed parenthesis in expression")
            closing = self._consume()
            return dataclasses.replace(inner, span=(token.start, closing.end), grouped=True)
        if token.kind == "IDENT":
            self._consume()
            upper = token.value.upper()
            if upper == "NULL":
                return LiteralExpr(None, span=span, raw=raw)
            if upper == "TRUE":
                return LiteralExpr(True, span=span, raw=raw)
            if upper == "FALSE":
                return LiteralExpr(False, span=span, raw=raw)
            if self._peek().kind == "LPAREN":
                return self._parse_call(upper, token)
            return ColumnRefExpr(token.value, span=span, raw=raw)
        raise ExpressionParseError(f"Unexpected token {token.value!r}")

    def _parse_call(self, name: str, name_token: _Token) -> Expr:
        if name not in self._dialect.functions:
            raise ExpressionParseError(f"Unsupported expression function: {name}")
        opening = self._consume()
        self._enter()
        args: list[Expr] = []
        try:
            if self._peek().kind != "RPAREN":
                while True:
                    args.append(self._parse_or())
                    if self._peek().kind == "COMMA":
                        self._consume()
                        continue
                    break
            if self._peek().kind != "RPAREN":
                raise ExpressionParseError(f"Unclosed call to {name}")
            closing = self._consume()
        finally:
            self._exit()
        span = (name_token.start, closing.end)
        name_span = (name_token.start, name_token.end)
        paren_span = (opening.start, closing.end)
        if name == "IIF":
            if len(args) != 3:
                raise ExpressionParseError("IIF requires exactly 3 arguments")
            return ConditionalExpr(
                args[0], args[1], args[2], span=span, name_span=name_span, paren_span=paren_span
            )
        return CallExpr(name, tuple(args), span=span, name_span=name_span, paren_span=paren_span)


def parse_dialect_expression(text: str, dialect: Dialect) -> Expr:
    """Parse already-prepared text (see :meth:`Dialect.prepare`) with a dialect front-end."""
    expression = _Parser(text, _tokenize(text, dialect), dialect).parse()
    if _tree_depth(expression) > MAX_TREE_DEPTH:
        raise ExpressionParseError("Expression nesting exceeds limit")
    return expression


def parse_expression(source: str) -> Expr:
    """Parse one source ETL expression into a deterministic AST."""
    return parse_dialect_expression(GENERIC.prepare(source), GENERIC)


def _tree_depth(root: Expr) -> int:
    """Measure depth iteratively; operator chains parse left-deep without the parser guard."""
    deepest = 0
    stack: list[tuple[object, int]] = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        deepest = max(deepest, depth)
        if deepest > MAX_TREE_DEPTH:
            return deepest
        if dataclasses.is_dataclass(node) and not isinstance(node, type):
            for item in dataclasses.fields(node):
                value = getattr(node, item.name)
                children = value if isinstance(value, (list, tuple)) else (value,)
                stack.extend(
                    (child, depth + 1)
                    for child in children
                    if dataclasses.is_dataclass(child) and not isinstance(child, type)
                )
    return deepest


# --------------------------------------------------------------------------- generic emitters


def _reject_lenient(expr: LiteralExpr | ColumnRefExpr) -> None:
    if expr.lenient:
        raise ExpressionParseError("Token is outside the generic expression grammar")


def _function(expr: CallExpr, target: str) -> FunctionSpec:
    spec = FUNCTION_CATALOG.get(expr.name)
    count = len(expr.args)
    if (
        spec is None
        or count < spec.min_args
        or (spec.max_args is not None and count > spec.max_args)
    ):
        raise ExpressionParseError(f"Unsupported {target} arity/function: {expr.name}/{count}")
    return spec


def emit_m(expr: Expr) -> str:
    """Emit Power Query M code for a parsed expression AST."""
    if isinstance(expr, LiteralExpr):
        _reject_lenient(expr)
        if expr.value is None:
            return "null"
        if isinstance(expr.value, bool):
            return "true" if expr.value else "false"
        if isinstance(expr.value, str):
            return m_string(expr.value)
        return str(expr.value)
    if isinstance(expr, ColumnRefExpr):
        _reject_lenient(expr)
        return f"Record.Field(_, {m_string(expr.name)})"
    if isinstance(expr, UnaryExpr):
        operand = emit_m(expr.operand)
        return f"(not ({operand}))" if expr.operator == "not" else f"(-({operand}))"
    if isinstance(expr, ConditionalExpr):
        return (
            f"(if {emit_m(expr.condition)} then {emit_m(expr.when_true)} "
            f"else {emit_m(expr.when_false)})"
        )
    if isinstance(expr, BinaryExpr):
        op = "<>" if expr.operator == "!=" else expr.operator
        if op == "+" and _is_text_expr(expr.left, expr.right):
            return f"(Text.From({emit_m(expr.left)}) & Text.From({emit_m(expr.right)}))"
        return f"({emit_m(expr.left)} {op} {emit_m(expr.right)})"
    return _function(expr, "M").m(expr.args)


_PYSPARK_OPERATORS = {
    "=": "==",
    "!=": "!=",
    "<": "<",
    "<=": "<=",
    ">": ">",
    ">=": ">=",
    "+": "+",
    "-": "-",
    "*": "*",
    "/": "/",
    "and": "&",
    "or": "|",
}


def emit_pyspark(expr: Expr) -> str:
    """Emit PySpark ``F.*`` expression code for a parsed expression AST."""
    if isinstance(expr, LiteralExpr):
        _reject_lenient(expr)
        if expr.value is None:
            return "F.lit(None)"
        if isinstance(expr.value, bool):
            return f"F.lit({expr.value})"
        if isinstance(expr.value, str):
            return f"F.lit({json.dumps(expr.value)})"
        return f"F.lit({expr.value})"
    if isinstance(expr, ColumnRefExpr):
        _reject_lenient(expr)
        return f"F.col({json.dumps(expr.name)})"
    if isinstance(expr, UnaryExpr):
        operand = emit_pyspark(expr.operand)
        return f"(~({operand}))" if expr.operator == "not" else f"(-({operand}))"
    if isinstance(expr, ConditionalExpr):
        return (
            f"F.when({emit_pyspark(expr.condition)}, {emit_pyspark(expr.when_true)})"
            f".otherwise({emit_pyspark(expr.when_false)})"
        )
    if isinstance(expr, BinaryExpr):
        if expr.operator == "+" and _is_text_expr(expr.left, expr.right):
            if isinstance(expr.left, ColumnRefExpr):
                _reject_lenient(expr.left)
                return (
                    f"F.concat(F.col({json.dumps(expr.left.name)}).cast('string'), "
                    f"{emit_pyspark(expr.right)}.cast('string'))"
                )
            return (
                f"F.concat(({emit_pyspark(expr.left)}).cast('string'), "
                f"({emit_pyspark(expr.right)}).cast('string'))"
            )
        py_op = _PYSPARK_OPERATORS[expr.operator]
        return f"(({emit_pyspark(expr.left)}) {py_op} ({emit_pyspark(expr.right)}))"
    return _function(expr, "PySpark").pyspark(expr.args)


def _is_text_node(node: Expr) -> bool:
    if isinstance(node, LiteralExpr) and isinstance(node.value, str):
        return True
    if isinstance(node, CallExpr):
        spec = FUNCTION_CATALOG.get(node.name)
        return spec is not None and spec.text_result
    if isinstance(node, BinaryExpr) and node.operator == "+":
        return _is_text_node(node.left) or _is_text_node(node.right)
    if isinstance(node, ConditionalExpr):
        return _is_text_node(node.when_true) or _is_text_node(node.when_false)
    return False


def _is_text_expr(left: Expr, right: Expr) -> bool:
    return _is_text_node(left) or _is_text_node(right)


def translate_expression_ast(source: str, target: TargetDialect) -> str | None:
    """Translate an expression via the deterministic AST, returning None when unsupported."""
    try:
        ast_node = parse_expression(source)
        return emit_m(ast_node) if target == "dataflow" else emit_pyspark(ast_node)
    except (ExpressionParseError, RecursionError):
        return None
