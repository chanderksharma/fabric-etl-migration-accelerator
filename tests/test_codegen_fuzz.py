"""Property-based fuzzing of the Fabric code generators with hostile source metadata.

The fast variants run in every CI build. The ``fuzz``-marked variants replay the same
properties with ``HYPOTHESIS_MAX_EXAMPLES`` examples (nightly: 10000) and are skipped
when that variable is unset::

    HYPOTHESIS_MAX_EXAMPLES=10000 pytest -m fuzz tests/test_codegen_fuzz.py --no-cov
"""

from __future__ import annotations

import ast
import contextlib
import itertools
import json
import keyword
import os
import re
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from etl_migration_core.contracts.ir import (
    AssetType,
    EtlAsset,
    EtlEdge,
    EtlGraph,
    EtlNode,
    EtlPackage,
    EtlPort,
    GraphKind,
    NodeKind,
    SourceLocation,
    SourcePlatform,
)
from etl_migration_core.sources.informatica_powercenter import PowerCenterSourceAdapter
from etl_target_fabric.compilers.codegen_common import (
    M_KEYWORDS,
    NOTEBOOK_RUNTIME_NAMES,
    PYTHON_RESERVED_NAMES,
    parameter_name,
    pipeline_literal,
    safe_identifier,
)
from etl_target_fabric.compilers.expr_ast import (
    ExpressionParseError,
    TargetDialect,
    emit_m,
    emit_pyspark,
    parse_expression,
    translate_expression_ast,
)
from etl_target_fabric.compilers.ir import CompilationTarget, compile_asset
from etl_target_fabric.compilers.m_literals import m_text_is_well_formed

_COMPILATION_TARGETS: tuple[CompilationTarget, ...] = ("dataflow", "notebook", "pipeline")
_DIALECTS: tuple[TargetDialect, ...] = ("dataflow", "notebook")

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FORBIDDEN_NAMES = frozenset(
    {"__import__", "__builtins__", "eval", "exec", "compile", "os", "subprocess", "sys"}
)
_RUNTIME_BINDINGS = frozenset({"spark", "F", "Window"})

_NIGHTLY_EXAMPLES = os.environ.get("HYPOTHESIS_MAX_EXAMPLES", "").strip()
_HEALTH = [HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much]
FAST = settings(
    max_examples=200,
    deadline=None,
    database=None,
    derandomize=True,
    suppress_health_check=_HEALTH,
)
NIGHTLY = settings(
    max_examples=int(_NIGHTLY_EXAMPLES or "10000"),
    deadline=None,
    database=None,
    suppress_health_check=_HEALTH,
)
nightly_only = pytest.mark.skipif(
    not _NIGHTLY_EXAMPLES, reason="set HYPOTHESIS_MAX_EXAMPLES to run the nightly fuzz budget"
)

HOSTILE_FRAGMENTS = (
    "__import__('os').system('calc')",
    "eval('1')",
    "exec",
    "import os",
    "\n",
    "\r\n",
    "\r",
    "\t",
    "\x00",
    "\x0b",
    "\u2028",
    "'",
    '"',
    "'''",
    '"""',
    "\\",
    "\\n",
    "#",
    "#(lf)",
    "#(#)",
    "@",
    "@@",
    "@{pipeline().globalParameters.secret}",
    "@concat('a','b')",
    "@variables('x')",
    '" in let x = 1 in x',
    '") in Source //',
    "/*",
    "*/",
    "//",
    "let",
    "in",
    "shared",
    "section",
    "each",
    "spark",
    "F",
    "Window",
    "print",
    "class",
    "lambda",
    "None",
    "True",
    "_",
    "__debug__",
    "$$",
    "$",
    "{{WORKSPACE_ID}}",
    "{}",
    "()",
    "[]",
    ";",
    "=",
    ",",
    "é",
    "ǅ",
    "\U0001d518\U0001d52b\U0001d526",
    "١٢٣",
    "ﬁ",
    " ",
)

_fragment = st.sampled_from(HOSTILE_FRAGMENTS)
hostile_text = st.one_of(
    _fragment,
    st.text(max_size=24),
    st.lists(st.one_of(_fragment, st.text(max_size=4)), min_size=1, max_size=6).map("".join),
)
hostile_name = hostile_text.filter(bool)
hostile_variable = st.one_of(
    hostile_name, hostile_text.map(lambda text: f"$${text}"), st.just("$$")
)


@st.composite
def _expressions(draw: st.DrawFn, depth: int = 0) -> str:
    """Grammar-shaped PowerCenter expressions seeded with hostile literals and columns."""
    leaf: st.SearchStrategy[str] = st.one_of(
        st.integers(min_value=0, max_value=10**12).map(str),
        st.decimals(min_value=0, max_value=10**9, places=3, allow_nan=False).map(str),
        hostile_text.map(lambda text: "'" + text.replace("'", "''") + "'"),
        hostile_text.map(lambda text: '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'),
        hostile_name.filter(lambda text: not set(text) & set("[]\r\n")).map(
            lambda text: f"[{text}]"
        ),
        st.sampled_from(("Amount", "NULL", "TRUE", "FALSE", "let", "spark", "__import__")),
    )
    if depth >= 3:
        return draw(leaf)
    child = _expressions(depth + 1)
    shape = draw(st.integers(min_value=0, max_value=5))
    if shape == 0:
        return draw(leaf)
    if shape == 1:
        operator = draw(st.sampled_from(("+", "-", "*", "/", "=", "<>", "<=", ">", "AND", "OR")))
        return f"{draw(child)} {operator} {draw(child)}"
    if shape == 2:
        return f"NOT ({draw(child)})"
    if shape == 3:
        return f"IIF({draw(child)}, {draw(child)}, {draw(child)})"
    if shape == 4:
        name = draw(
            st.sampled_from(
                ("UPPER", "LTRIM", "TONUMBER", "ROUND", "COALESCE", "ISNULL", "EVAL", "__IMPORT__")
            )
        )
        arguments = draw(st.lists(child, min_size=1, max_size=3))
        return f"{name}({', '.join(arguments)})"
    return f"({draw(child)})"


expression_text = st.one_of(_expressions(), hostile_text, st.text(max_size=120))


# --------------------------------------------------------------------------- IR builders


@dataclass(frozen=True)
class _Case:
    package: EtlPackage
    asset: EtlAsset
    raw_values: tuple[str, ...]


def _mapping(
    prefix: str, mapping_name: str, names: list[str], port: str, expression: str
) -> EtlGraph:
    source, transform, target = names
    location = SourceLocation(
        path="estate.xml", object_path=f"MAPPING/{mapping_name}"
    )
    return EtlGraph(
        kind=GraphKind.MAPPING,
        nodes=(
            EtlNode(
                native_id=f"{prefix}{source}#src",
                name=source,
                operation="source",
                kind=NodeKind.SOURCE,
                source_location=location,
            ),
            EtlNode(
                native_id=f"{prefix}{transform}#exp",
                name=transform,
                operation="expression",
                kind=NodeKind.TRANSFORMATION,
                ports=(
                    EtlPort(
                        name=port,
                        direction="output",
                        data_type="string",
                        expression=expression,
                    ),
                ),
                source_location=location,
            ),
            EtlNode(
                native_id=f"{prefix}{target}#tgt",
                name=target,
                operation="target",
                kind=NodeKind.TARGET,
                source_location=location,
            ),
        ),
        edges=(
            EtlEdge(
                source=f"{prefix}{source}#src",
                target=f"{prefix}{transform}#exp",
                source_port=port,
                target_port=port,
            ),
            EtlEdge(
                source=f"{prefix}{transform}#exp",
                target=f"{prefix}{target}#tgt",
                source_port=port,
                target_port=port,
            ),
        ),
    )


def _pairs(names: list[str], values: list[str]) -> list[dict[str, str]]:
    return [{"name": name, "value": value} for name, value in zip(names, values, strict=False)]


@st.composite
def workflow_cases(draw: st.DrawFn) -> _Case:
    """A two-session PowerCenter workflow whose every untrusted string is hostile."""
    mapping_count = draw(st.integers(min_value=1, max_value=2))
    variables = draw(st.lists(hostile_variable, min_size=1, max_size=4))
    values = draw(st.lists(hostile_text, min_size=len(variables), max_size=len(variables)))
    pre_names = draw(st.lists(hostile_variable, max_size=2))
    pre_values = draw(st.lists(hostile_text, min_size=len(pre_names), max_size=len(pre_names)))
    graphs: list[EtlGraph] = []
    sessions: list[EtlNode] = []
    for index in range(mapping_count):
        mapping_name = draw(hostile_name)
        graphs.append(
            _mapping(
                f"m{index}:",
                mapping_name,
                draw(st.lists(hostile_name, min_size=3, max_size=3)),
                draw(hostile_name),
                draw(expression_text),
            )
        )
        session_name = draw(hostile_name)
        sessions.append(
            EtlNode(
                native_id=f"{session_name}#s{index}",
                name=session_name,
                operation="session",
                kind=NodeKind.TASK,
                properties={
                    "mapping_name": mapping_name,
                    "pre_assignments": _pairs(pre_names, pre_values),  # type: ignore[dict-item]
                    "post_assignments": _pairs(pre_values, pre_names),  # type: ignore[dict-item]
                },
            )
        )
    assignment_name = draw(hostile_name)
    assignment = EtlNode(
        native_id=f"{assignment_name}#asg",
        name=assignment_name,
        operation="assignment",
        kind=NodeKind.TASK,
        properties={"assignments": _pairs(variables, values)},  # type: ignore[dict-item]
    )
    start = EtlNode(native_id="start#ctl", name="Start", operation="start", kind=NodeKind.CONTROL)
    chain = [start, assignment, *sessions]
    orchestration = EtlGraph(
        kind=GraphKind.ORCHESTRATION,
        nodes=tuple(chain),
        edges=tuple(
            EtlEdge(source=left.native_id, target=right.native_id)
            for left, right in itertools.pairwise(chain)
        ),
    )
    asset_name = draw(hostile_name)
    asset = EtlAsset(
        native_id=asset_name,
        name=asset_name,
        asset_type=AssetType.WORKFLOW,
        mapping_graphs=tuple(graphs),
        orchestration_graph=orchestration,
    )
    package = EtlPackage(
        source_platform=SourcePlatform.INFORMATICA_POWERCENTER,
        source_product="Informatica PowerCenter",
        export_id=draw(hostile_name),
        assets=(asset,),
    )
    return _Case(package, asset, (*values, *pre_values, *pre_names))


@st.composite
def mapping_cases(draw: st.DrawFn) -> _Case:
    """A single hostile mapping, the shape of most compiled PowerCenter assets."""
    name = draw(hostile_name)
    graph = _mapping(
        "",
        name,
        draw(st.lists(hostile_name, min_size=3, max_size=3)),
        draw(hostile_name),
        draw(expression_text),
    )
    asset = EtlAsset(
        native_id=name, name=name, asset_type=AssetType.MAPPING, mapping_graphs=(graph,)
    )
    package = EtlPackage(
        source_platform=SourcePlatform.INFORMATICA_POWERCENTER,
        source_product="Informatica PowerCenter",
        export_id="repo",
        assets=(asset,),
    )
    return _Case(package, asset, ())


# --------------------------------------------------------------------------- properties


def _assert_safe_python(code: str) -> None:
    tree = ast.parse(code)
    for node in ast.walk(tree):
        assert not isinstance(node, ast.Import), ast.unparse(node)
        if isinstance(node, ast.ImportFrom):
            assert node.module == "pyspark.sql", ast.unparse(node)
        if isinstance(node, ast.Name):
            # A node called "exec" may legitimately become a DataFrame variable; it must
            # never be called and dunder builtins must never appear at all.
            assert not node.id.startswith("__"), ast.unparse(node)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in _FORBIDDEN_NAMES, ast.unparse(node)
        if isinstance(node, ast.Attribute):
            assert node.attr != "system" and not node.attr.startswith("__"), ast.unparse(node)
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    assert target.id not in _RUNTIME_BINDINGS, ast.unparse(node)
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            assert _IDENTIFIER.fullmatch(node.name), node.name


def _is_literal_pipeline_string(value: str) -> bool:
    return not value.startswith("@") or value.startswith("@@")


def _assert_safe_pipeline(code: str, raw_values: tuple[str, ...]) -> None:
    content = json.loads(code)
    properties = content["properties"]
    assert all(_IDENTIFIER.fullmatch(name) for name in properties.get("variables", {}))
    for activity in properties["activities"]:
        type_properties = activity.get("typeProperties", {})
        if activity["type"] == "SetVariable":
            assert _IDENTIFIER.fullmatch(type_properties["variableName"])
            value = type_properties["value"]
            assert isinstance(value, str)
            assert _is_literal_pipeline_string(value), value
            assert value in {pipeline_literal("" if raw == "''" else raw) for raw in raw_values}
        for parameter in type_properties.get("parameters", {}).values():
            assert re.fullmatch(r"@variables\('[A-Za-z_][A-Za-z0-9_]*'\)", parameter["value"])


def _check_case(case: _Case) -> None:
    for target in _COMPILATION_TARGETS:
        candidate = compile_asset(case.package, case.asset, target)
        assert candidate.target == target
        if candidate.deployable:
            assert candidate.validation_state == "generated_unvalidated"
        if target == "dataflow":
            assert m_text_is_well_formed(candidate.code), candidate.code
        elif target == "notebook":
            _assert_safe_python(candidate.code)
        elif candidate.code:
            _assert_safe_pipeline(candidate.code, case.raw_values)


@FAST
@given(case=workflow_cases())
def test_hostile_workflows_compile_to_structurally_safe_code(case: _Case) -> None:
    _check_case(case)


@FAST
@given(case=mapping_cases())
def test_hostile_mappings_compile_to_structurally_safe_code(case: _Case) -> None:
    _check_case(case)


@pytest.mark.fuzz
@nightly_only
@NIGHTLY
@given(case=st.one_of(workflow_cases(), mapping_cases()))
def test_hostile_assets_compile_to_structurally_safe_code_nightly(case: _Case) -> None:
    _check_case(case)


# --------------------------------------------------------------------------- naming helpers


def _check_naming(raw: str) -> None:
    name = parameter_name(raw)
    if raw.lstrip("$"):
        assert _IDENTIFIER.fullmatch(name), name
        assert name not in PYTHON_RESERVED_NAMES
    else:
        assert name == ""
    identifier = safe_identifier(raw)
    assert _IDENTIFIER.fullmatch(identifier), identifier
    assert not keyword.iskeyword(identifier)
    assert identifier not in M_KEYWORDS
    assert identifier not in NOTEBOOK_RUNTIME_NAMES
    literal = pipeline_literal(raw)
    assert _is_literal_pipeline_string(literal)
    special_runs = re.compile(r"^@+|@+(?=\{)")
    assert all(len(run) % 2 == 0 for run in special_runs.findall(literal)), literal
    unescaped = special_runs.sub(lambda match: match.group(0)[: len(match.group(0)) // 2], literal)
    assert unescaped == raw


@FAST
@given(raw=hostile_variable)
def test_naming_helpers_always_emit_safe_identifiers(raw: str) -> None:
    _check_naming(raw)


@pytest.mark.fuzz
@nightly_only
@NIGHTLY
@given(raw=st.one_of(hostile_variable, st.text()))
def test_naming_helpers_always_emit_safe_identifiers_nightly(raw: str) -> None:
    _check_naming(raw)


# --------------------------------------------------------------------------- expression AST

_PYSPARK_NAMES = frozenset({"F"})


def _check_expression(source: str) -> None:
    try:
        parsed = parse_expression(source)
    except ExpressionParseError:
        parsed = None
    for target in _DIALECTS:
        translated = translate_expression_ast(source, target)
        if parsed is None:
            assert translated is None
        if translated is None:
            continue
        if target == "dataflow":
            # m_string leaves control characters other than CR/LF raw; compile_asset then
            # fails closed to a scaffold, which the compile-level properties assert.
            if not any(character < " " for character in translated):
                assert m_text_is_well_formed(f"let Result = {translated} in Result"), translated
        else:
            tree = ast.parse(translated, mode="eval")
            names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
            assert names <= _PYSPARK_NAMES, (translated, names)
    if parsed is not None:
        for emit in (emit_m, emit_pyspark):
            with contextlib.suppress(ExpressionParseError):
                assert isinstance(emit(parsed), str)


@FAST
@given(source=expression_text)
@example(source="1 + " * 40 + "1")
@example(source="NOT " * 40 + "TRUE")
@example(source="(" * 40 + "1" + ")" * 40)
@example(source="&#10;__import__('os')&#10;")
@example(source="'\" in let x = 1 in x'")
@example(source="'@{pipeline().globalParameters.secret}'")
@example(source="[" + "a" * 4000 + "]")
@example(source="9" * 4096)
def test_expression_translation_returns_or_fails_closed(source: str) -> None:
    _check_expression(source)


@pytest.mark.fuzz
@nightly_only
@NIGHTLY
@given(source=st.one_of(expression_text, st.text(max_size=120)))
def test_expression_translation_returns_or_fails_closed_nightly(source: str) -> None:
    _check_expression(source)


# --------------------------------------------------------------------------- regressions
#
# Each test below reproduces a defect this suite found (now fixed) and guards against its return.

_LONG_CHAIN = "1+" * 1500 + "1"


def test_source_binding_key_cannot_inject_notebook_code(tmp_path: Path) -> None:
    source = 'Orders" + __import__("os").getcwd() + "'
    chain = (source, "SQ_Orders", "FLT", "OrdersCurated")
    kinds = ("SOURCE", "TRANSFORMATION", "TRANSFORMATION", "TARGET")
    instances = "".join(
        f"<INSTANCE NAME={quoteattr(name)} TRANSFORMATION_NAME={quoteattr(name)} TYPE={kind!r}/>"
        for name, kind in zip(chain, kinds, strict=True)
    )
    connectors = "".join(
        f'<CONNECTOR FROMFIELD="Amount" FROMINSTANCE={quoteattr(left)} '
        f'TOFIELD="Amount" TOINSTANCE={quoteattr(right)}/>'
        for left, right in itertools.pairwise(chain)
    )
    export = tmp_path / "injection.xml"
    export.write_text(
        '<?xml version="1.0"?><POWERMART><REPOSITORY NAME="R"><FOLDER NAME="Sales">'
        f'<SOURCE DATABASETYPE="Flat File" NAME={quoteattr(source)}>'
        '<SOURCEFIELD DATATYPE="decimal" FIELDNUMBER="1" NAME="Amount"/></SOURCE>'
        '<TARGET DATABASETYPE="Flat File" NAME="OrdersCurated">'
        '<TARGETFIELD DATATYPE="decimal" FIELDNUMBER="1" NAME="Amount"/></TARGET>'
        '<MAPPING NAME="m_orders"><TRANSFORMATION NAME="SQ_Orders" TYPE="Source Qualifier"/>'
        '<TRANSFORMATION NAME="FLT" TYPE="Filter">'
        '<TABLEATTRIBUTE NAME="Filter Condition" VALUE="Amount &gt; 0"/></TRANSFORMATION>'
        f"{instances}{connectors}</MAPPING></FOLDER></REPOSITORY></POWERMART>",
        encoding="utf-8",
    )
    adapter = PowerCenterSourceAdapter()
    match = adapter.probe(export, export.name)
    assert match is not None
    package = adapter.parse(export, match)

    notebook = compile_asset(package, package.assets[0], "notebook")

    assert notebook.deployable
    _assert_safe_python(notebook.code)


@pytest.mark.parametrize("target", _DIALECTS)
def test_long_operator_chain_fails_closed_in_expression_ast(target: TargetDialect) -> None:
    assert translate_expression_ast(_LONG_CHAIN, target) is None


def _single_expression_case(expression: str) -> _Case:
    graph = _mapping("", "m_expr", ["Orders", "Literals", "Out"], "Label", expression)
    asset = EtlAsset(
        native_id="m_expr", name="m_expr", asset_type=AssetType.MAPPING, mapping_graphs=(graph,)
    )
    package = EtlPackage(
        source_platform=SourcePlatform.INFORMATICA_POWERCENTER,
        source_product="Informatica PowerCenter",
        export_id="repo",
        assets=(asset,),
    )
    return _Case(package, asset, ())


@pytest.mark.parametrize("target", _COMPILATION_TARGETS)
def test_compile_asset_survives_a_long_operator_chain(target: CompilationTarget) -> None:
    case = _single_expression_case(_LONG_CHAIN)
    compile_asset(case.package, case.asset, target)


def test_deep_left_chain_notebook_is_parseable_or_scaffolded() -> None:
    case = _single_expression_case("[a] and " * 120 + "[a]")
    notebook = compile_asset(case.package, case.asset, "notebook")
    if notebook.deployable:
        ast.parse(notebook.code)


def test_non_ascii_digit_literal_is_normalised_or_scaffolded() -> None:
    case = _single_expression_case("\u0661\u0662\u0663")
    notebook = compile_asset(case.package, case.asset, "notebook")
    if notebook.deployable:
        ast.parse(notebook.code)


@pytest.mark.parametrize("target", _DIALECTS)
def test_overflowing_decimal_literal_is_not_emitted_as_inf(target: TargetDialect) -> None:
    translated = translate_expression_ast("ABS(" + "9" * 400 + ".0)", target)
    assert translated is None or "inf" not in translated


def test_pipeline_values_cannot_smuggle_string_interpolation() -> None:
    value = "x @{pipeline().globalParameters.secret}"
    case = _single_expression_case("'ok'")
    session = EtlNode(
        native_id="s1",
        name="s1",
        operation="session",
        kind=NodeKind.TASK,
        properties={"mapping_name": "m_expr"},
    )
    assignment = EtlNode(
        native_id="asg",
        name="asg",
        operation="assignment",
        kind=NodeKind.TASK,
        properties={"assignments": [{"name": "$$Leak", "value": value}]},
    )
    asset = case.asset.model_copy(
        update={
            "asset_type": AssetType.WORKFLOW,
            "orchestration_graph": EtlGraph(
                kind=GraphKind.ORCHESTRATION,
                nodes=(assignment, session),
                edges=(EtlEdge(source="asg", target="s1"),),
            ),
        }
    )
    pipeline = compile_asset(case.package, asset, "pipeline")
    activities = json.loads(pipeline.code)["properties"]["activities"]
    emitted = next(item for item in activities if item["type"] == "SetVariable")
    assert re.search(r"(?<!@)@\{", emitted["typeProperties"]["value"]) is None
