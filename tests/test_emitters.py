"""Conformance of the per-operation IR emitters against hostile source metadata.

Every registered emitter must have a hostile case below. Names the compiler passes in
(``ctx.name``, ``ctx.sources``) are already safe identifiers; everything else (binding keys,
port names, group names, literals) is untrusted and must stay inside string literals.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable

import pytest
from pydantic import JsonValue
from test_codegen_fuzz import _assert_safe_python
from test_codegen_safety import _PAYLOAD, _assert_no_injected_python, _assert_plain_m_names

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
    SourcePlatform,
)
from etl_target_fabric.compilers.emitters import (
    IR_EMITTERS,
    EmitterContext,
    EmitterRegistry,
    OperationEmitter,
    StreamSplittingEmitter,
    Unsupported,
)
from etl_target_fabric.compilers.emitters.ir_operations import FilterEmitter
from etl_target_fabric.compilers.ir import SUPPORTED_MAPPING_OPERATIONS, compile_asset
from etl_target_fabric.compilers.m_emit import format_m_shared_query
from etl_target_fabric.compilers.m_literals import m_text_is_well_formed

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_M_STRING = re.compile(r'"(?:[^"]|"")*"')
HOSTILE_TEXTS = (
    _PAYLOAD,
    f"a\n{_PAYLOAD}\nb",
    f"x\r\n{_PAYLOAD}",
    '" in let x = 1 in x',
    '") in Source //',
    "#(lf)#(#)",
    "@{pipeline().globalParameters.secret}",
    "let",
    "spark",
    "'''",
    '"""',
    "\\",
    "é ǅ",
    "a b = c",
)

Case = tuple[EtlNode, list[str], list[EtlEdge], dict[str, EtlNode]]


def _upstream(text: str, suffix: str = "") -> EtlNode:
    return EtlNode(
        native_id=f"up{suffix}:{text}",
        name=f"{text}{suffix}",
        operation="source",
        kind=NodeKind.SOURCE,
    )


def _single_input(node: EtlNode, text: str) -> Case:
    upstream = _upstream(text)
    edges = [
        EtlEdge(source=upstream.native_id, target=node.native_id, source_port=text,
                target_port=f"{text} renamed"),
        EtlEdge(source=upstream.native_id, target=node.native_id, source_port="Amount",
                target_port=text),
    ]
    return node, ["stage_src"], edges, {upstream.native_id: upstream}


def _node(
    text: str,
    operation: str,
    kind: NodeKind = NodeKind.TRANSFORMATION,
    *,
    ports: tuple[EtlPort, ...] = (),
    properties: dict[str, JsonValue] | None = None,
) -> EtlNode:
    return EtlNode(
        native_id=f"n:{text}",
        name=text,
        operation=operation,
        kind=kind,
        ports=ports,
        properties=properties or {},
    )


def _quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _source(text: str) -> Case:
    return _node(text, "source", NodeKind.SOURCE), [], [], {}


def _source_qualifier(operation: str) -> Callable[[str], Case]:
    def build(text: str) -> Case:
        properties: dict[str, JsonValue] = {
            "Source Filter": f"Amount = {_quoted(text)}",
            "Select Distinct": "YES",
        }
        return _single_input(_node(text, operation, properties=properties), text)

    return build


def _filter(text: str) -> Case:
    properties: dict[str, JsonValue] = {"condition": f"Amount = {_quoted(text)}"}
    return _single_input(_node(text, "filter", properties=properties), text)


def _expression(text: str) -> Case:
    ports = (
        EtlPort(name=text, direction="output", data_type="string", expression=_quoted(text)),
        EtlPort(name=f"{text}_v", direction="output", data_type="string", expression="'x'"),
    )
    properties: dict[str, JsonValue] = {"local_variable_ports": [f"{text}_v"]}
    node = _node(text, "expression", ports=ports, properties=properties)
    return _single_input(node, text)


def _aggregator(text: str) -> Case:
    ports = (
        EtlPort(name=text, direction="input_output", data_type="string"),
        EtlPort(name=f"{text} total", direction="output", data_type="decimal",
                expression="SUM(Amount)"),
    )
    node = _node(text, "aggregator", ports=ports,
                 properties={"port_expression_types": {text: "GROUPBY"}})
    return _single_input(node, text)


def _custom_transformation(text: str) -> Case:
    node = _node(text, "custom_transformation",
                 properties={"metadata_extensions": {"SQL_Query": text}})
    return _single_input(node, text)


def _target(text: str) -> Case:
    return _single_input(_node(text, "target", NodeKind.TARGET), text)


def _joiner(text: str) -> Case:
    left, right = _upstream(text, "L"), _upstream(text, "R")
    node = _node(text, "joiner", properties={"Join Condition": "Id = Id",
                                             "Join Type": "Full Outer Join"})
    edges = [
        EtlEdge(source=left.native_id, target=node.native_id, source_port=text,
                target_port=f"{text} left"),
        EtlEdge(source=right.native_id, target=node.native_id, source_port=text,
                target_port=f"{text} right"),
    ]
    return node, ["stage_l", "stage_r"], edges, {left.native_id: left, right.native_id: right}


def _router(text: str) -> Case:
    out_port = f"{text} out"
    node = _node(
        text,
        "router",
        ports=(EtlPort(name=out_port, direction="output", data_type="string"),),
        properties={
            "router_groups": [
                {"name": text, "type": "OUTPUT", "expression": f"Amount = {_quoted(text)}"},
                {"name": f"{text} default", "type": "OUTPUT/DEFAULT", "expression": ""},
            ],
            "port_groups": {out_port: text},
            "port_ref_fields": {out_port: text},
        },
    )
    return _single_input(node, text)


HOSTILE_CASES: dict[str, Callable[[str], Case]] = {
    "source": _source,
    "source_qualifier": _source_qualifier("source_qualifier"),
    "xml_source_qualifier": _source_qualifier("xml_source_qualifier"),
    "filter": _filter,
    "expression": _expression,
    "aggregator": _aggregator,
    "custom_transformation": _custom_transformation,
    "target": _target,
    "joiner": _joiner,
    "router": _router,
}


def _context(text: str, case: Case) -> EmitterContext:
    _, sources, edges, by_id = case
    return EmitterContext(
        name="stage_q",
        sources=list(sources),
        binding_key=text,
        incoming_edges=edges,
        by_id=by_id,
        used_names={"stage_q", *sources},
        edge_sources=dict(enumerate(sources)),
    )


def _assert_safe_m(steps: list[str], result: str) -> None:
    assert _IDENTIFIER.fullmatch(result), result
    code = "section Section1;\n" + format_m_shared_query("stage_q", steps, result)
    assert m_text_is_well_formed(code), code
    _assert_plain_m_names(code)
    assert "__import__" not in _M_STRING.sub('""', code), code


def _check_dataflow(emitter: OperationEmitter, text: str, case: Case) -> None:
    node = case[0]
    contexts = [_context(text, case)]
    if isinstance(emitter, StreamSplittingEmitter):
        # No plan means the compiler scaffolds the asset (fail closed).
        plans = emitter.plan_dataflow_routes(node, "stage_q") or []
        contexts = []
        for plan in plans:
            assert _IDENTIFIER.fullmatch(plan.name), plan.name
            ctx = _context(text, case)
            ctx.name, ctx.route = plan.name, plan
            contexts.append(ctx)
    for ctx in contexts:
        emitted = emitter.emit_dataflow(ctx, node)
        if isinstance(emitted, Unsupported):
            assert emitted.diagnostic == f"Unsupported {node.operation} configuration"
            continue
        _assert_safe_m(emitted.steps, emitted.result)


def _check_notebook(emitter: OperationEmitter, text: str, case: Case) -> None:
    node = case[0]
    ctx = _context(text, case)
    reserved_before = set(ctx.used_names)
    emitted = emitter.emit_notebook(ctx, node)
    if isinstance(emitted, Unsupported):
        assert emitted.diagnostic == f"Unsupported {node.operation} configuration"
        return
    code = "\n".join(emitted.statements)
    _assert_no_injected_python(code)
    _assert_safe_python(code)
    route_names = {variable for _group, variable in emitted.route_outputs}
    assert all(_IDENTIFIER.fullmatch(name) for name in route_names)
    allowed = reserved_before | ctx.used_names | route_names
    for statement in ast.parse(code).body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                assert isinstance(target, ast.Name) and target.id in allowed, ast.unparse(statement)


def test_every_registered_emitter_has_a_hostile_conformance_case() -> None:
    assert set(HOSTILE_CASES) == set(IR_EMITTERS.operations())
    assert IR_EMITTERS.operations() == SUPPORTED_MAPPING_OPERATIONS


@pytest.mark.parametrize("operation", sorted(HOSTILE_CASES))
@pytest.mark.parametrize("text", HOSTILE_TEXTS)
def test_emitters_keep_hostile_metadata_inside_literals(operation: str, text: str) -> None:
    emitter = IR_EMITTERS.get(operation)
    assert emitter is not None
    _check_dataflow(emitter, text, HOSTILE_CASES[operation](text))
    _check_notebook(emitter, text, HOSTILE_CASES[operation](text))


@pytest.mark.parametrize("operation", sorted(HOSTILE_CASES))
def test_emitters_translate_their_reference_case(operation: str) -> None:
    """A benign case must not be Unsupported, or the hostile run proves nothing."""
    emitter = IR_EMITTERS.get(operation)
    assert emitter is not None
    case = HOSTILE_CASES[operation]("Amount")
    node = case[0]
    if isinstance(emitter, StreamSplittingEmitter):
        assert emitter.plan_dataflow_routes(node, "stage_q")
    else:
        assert not isinstance(emitter.emit_dataflow(_context("Amount", case), node), Unsupported)
    notebook = emitter.emit_notebook(_context("Amount", case), node)
    assert not isinstance(notebook, Unsupported) or emitter.notebook_binding_fallback


def test_registry_rejects_duplicate_operations() -> None:
    registry = EmitterRegistry([FilterEmitter()])
    with pytest.raises(ValueError, match="filter"):
        registry.register(FilterEmitter())


def _package(operation: str) -> tuple[EtlPackage, EtlAsset]:
    nodes = (
        EtlNode(native_id="src", name="Orders", operation="source", kind=NodeKind.SOURCE),
        EtlNode(native_id="mid", name="Mystery", operation=operation,
                kind=NodeKind.TRANSFORMATION),
        EtlNode(native_id="tgt", name="Out", operation="target", kind=NodeKind.TARGET),
    )
    graph = EtlGraph(
        kind=GraphKind.MAPPING,
        nodes=nodes,
        edges=(EtlEdge(source="src", target="mid"), EtlEdge(source="mid", target="tgt")),
    )
    asset = EtlAsset(native_id="m", name="m", asset_type=AssetType.MAPPING,
                     mapping_graphs=(graph,))
    package = EtlPackage(
        source_platform=SourcePlatform.INFORMATICA_POWERCENTER,
        source_product="Informatica PowerCenter",
        export_id="repo",
        assets=(asset,),
    )
    return package, asset


def test_unknown_operations_fail_closed_per_target() -> None:
    package, asset = _package("lookup")

    dataflow = compile_asset(package, asset, "dataflow")
    notebook = compile_asset(package, asset, "notebook")

    assert not dataflow.deployable
    assert dataflow.diagnostics == ("Unsupported operations: lookup",)
    assert "mystery = require_transform(\"mid\")(orders)" in notebook.code
    assert "transform_bindings['mid'] (lookup)" in notebook.required_bindings


def test_unsupported_router_configuration_scaffolds_the_notebook() -> None:
    package, asset = _package("router")

    notebook = compile_asset(package, asset, "notebook")

    assert not notebook.deployable
    assert notebook.diagnostics == ("Unsupported router configuration",)
