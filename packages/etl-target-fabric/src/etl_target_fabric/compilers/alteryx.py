"""Local review candidates for an explicitly bounded compiler subset."""

import hashlib
import heapq
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from etl_migration_core.contracts.ir import AssetType, SourcePlatform
from etl_migration_core.sources.alteryx import AlteryxSourceAdapter
from etl_migration_core.sources.alteryx.graph import (
    GRAPH_VERSION,
    GraphNode,
    WorkflowGraph,
    WorkflowParseError,
)
from etl_target_fabric.assessment.support_matrix import (
    REGISTRY_VERSION,
    RULES_VERSION,
)
from etl_target_fabric.assessment.support_matrix import (
    alteryx_support_for as _support_for,
)
from etl_target_fabric.compilers.codegen_common import safe_identifier, unique_name
from etl_target_fabric.compilers.emitters.alteryx_operations import (
    ALTERYX_EMITTERS,
    AlteryxDagContext,
    AlteryxLinearContext,
    ExtraQuery,
)
from etl_target_fabric.compilers.emitters.alteryx_support import Target as Target
from etl_target_fabric.compilers.emitters.alteryx_support import fromstring as fromstring
from etl_target_fabric.compilers.m_emit import (
    M_NOT_WELL_FORMED,
    format_m_shared_query,
    m_must_fail_closed,
)
from etl_target_fabric.compilers.m_literals import m_string

COMPILER_VERSION = "2.4.0"

_SOURCE_OPERATIONS = frozenset({"inputdata", "dbfileinput", "textinput"})
_OUTPUT_OPERATIONS = frozenset({"outputdata", "dbfileoutput", "browse"})


class DataflowQueryGroup(BaseModel):
    """A Fabric query group derived from an Alteryx ToolContainer."""

    id: str
    name: str
    description: str
    parent_id: str | None = None
    order: int


class Candidate(BaseModel):
    """A native translation or explicit migration scaffold."""

    workflow: str
    target: Target
    validation_state: Literal["blocked", "generated_unvalidated", "scaffold"]
    translation_mode: Literal["native", "scaffold"] = "native"
    deployable: bool = False
    definition_ready: bool = False
    runtime_ready: bool = False
    source_sha256: str
    code_sha256: str
    compiler_version: str = COMPILER_VERSION
    graph_version: str = GRAPH_VERSION
    registry_version: str = REGISTRY_VERSION
    rules_version: str = RULES_VERSION
    code: str = ""
    diagnostics: list[str] = Field(default_factory=list)
    required_bindings: list[str] = Field(default_factory=list)
    artifact_path: str | None = None
    definition_files: list[str] = Field(default_factory=list)
    definition_queries: list[str] = Field(default_factory=list)
    loaded_queries: list[str] = Field(default_factory=list)
    query_groups: list[DataflowQueryGroup] = Field(default_factory=list)
    query_group_assignments: dict[str, str] = Field(default_factory=dict)
    source_platform: SourcePlatform = SourcePlatform.ALTERYX
    source_product: str = "Alteryx Designer"
    asset_type: AssetType = AssetType.WORKFLOW
    native_id: str | None = None
    folder: str | None = None


@dataclass(frozen=True)
class DagCompilation:
    code: str
    required_bindings: list[str]
    definition_queries: list[str]
    loaded_queries: list[str]
    query_groups: list[DataflowQueryGroup]
    query_group_assignments: dict[str, str]



def generate_candidate(
    path: Path, target: Target, *, graph: WorkflowGraph | None = None
) -> Candidate:
    """Compile review-only transformations without executing source content.

    Notebook output for a single chain of tools uses the linear (``df = df...``) form;
    any other supported graph, and every Dataflow, uses the DAG form.
    """
    try:
        graph = graph or AlteryxSourceAdapter().legacy_graph(path)
        if target == "pipeline":
            message = (
                "Alteryx pipeline generation is available only for mixed-item bundles"
            )
            return Candidate(
                workflow=path.name,
                target=target,
                validation_state="scaffold",
                translation_mode="scaffold",
                source_sha256=graph.sha256,
                code_sha256=hashlib.sha256(message.encode()).hexdigest(),
                code=message,
                diagnostics=[message],
            )
        diagnostics = _graph_diagnostics(graph)
        executable = tuple(
            node
            for node in graph.nodes
            if _support_for(node.plugin) != "neutral" or node.name.casefold() == "browse"
        )
        executable_ids = {node.id for node in executable}
        if any(
            source not in executable_ids or destination not in executable_ids
            for source, destination, _ in graph.edges
        ):
            diagnostics.append("Connections to context-only nodes are unsupported")
        nodes = _linear_nodes(executable, graph.edges)
        if target == "dataflow" or not nodes:
            dag_result = (
                _compile_supported_dag(
                    executable,
                    graph.nodes,
                    graph.edges,
                    target,
                    graph.sha256,
                    graph.destination_anchors,
                )
                if not diagnostics
                else None
            )
            if dag_result is not None:
                return _fail_closed_m(_dag_candidate(path.name, target, graph, dag_result))
            diagnostics.append("Only a supported linear or Union/CrossTab graph is native")
            if target == "dataflow":
                nodes = []
        return _fail_closed_m(_linear_candidate(path.name, target, graph, nodes, diagnostics))
    except WorkflowParseError as error:
        return Candidate(
            workflow=path.name,
            target=target,
            validation_state="blocked",
            source_sha256="",
            code_sha256=hashlib.sha256(b"").hexdigest(),
            diagnostics=[str(error)],
        )


def _graph_diagnostics(graph: WorkflowGraph) -> list[str]:
    diagnostics = list(graph.execution_issues)
    if graph.dependencies:
        diagnostics.append("Macro dependencies require independent redesign")
    if any(node.disabled for node in graph.nodes):
        diagnostics.append("Disabled-branch semantics are outside compiler coverage")
    return diagnostics


def _dag_candidate(
    workflow: str, target: Target, graph: WorkflowGraph, dag_result: DagCompilation
) -> Candidate:
    return Candidate(
        workflow=workflow,
        target=target,
        validation_state="generated_unvalidated",
        deployable=True,
        definition_ready=True,
        runtime_ready=not dag_result.required_bindings,
        source_sha256=graph.sha256,
        code_sha256=hashlib.sha256(dag_result.code.encode()).hexdigest(),
        code=dag_result.code,
        required_bindings=[
            *dag_result.required_bindings,
            "independent semantic parity",
        ],
        definition_queries=dag_result.definition_queries,
        loaded_queries=dag_result.loaded_queries,
        query_groups=dag_result.query_groups,
        query_group_assignments=dag_result.query_group_assignments,
    )


def _linear_candidate(
    workflow: str,
    target: Target,
    graph: WorkflowGraph,
    nodes: list[GraphNode],
    diagnostics: list[str],
) -> Candidate:
    """Translate a single chain of tools step by step, scaffolding on any diagnostic.

    Only Notebook output reaches native code here: Dataflow targets arrive with ``nodes``
    emptied and a diagnostic recorded, so they always produce the migration scaffold.
    """
    statements: list[str] = []
    required_bindings: list[str] = []
    for index, node in enumerate(nodes):
        diagnostics.extend(f"Tool {node.id}: {issue}" for issue in node.issues)
        operation = node.name.casefold()
        if _support_for(node.plugin) == "manual":
            diagnostics.append(f"Tool {node.id}: unrecognized plugin identity")
            continue
        if index == 0 and operation not in _SOURCE_OPERATIONS:
            diagnostics.append("A reviewed source binding is required at the graph root")
        emitter = ALTERYX_EMITTERS.get(operation)
        allowed = emitter.linear_configuration if emitter is not None else None
        if emitter is None or allowed is None:
            diagnostics.append(f"Tool {node.id}: {node.name} has no compiler coverage")
            continue
        if set(node.configuration) - allowed:
            diagnostics.append(f"Tool {node.id}: unsupported configuration")
            continue
        emitter.emit_linear(
            AlteryxLinearContext(
                index, index == len(nodes) - 1, statements, diagnostics, required_bindings
            ),
            node,
        )
    if diagnostics:
        code = _migration_scaffold(graph, target, diagnostics)
        required_bindings.append("manual implementation for unsupported Alteryx semantics")
    else:
        code = "from pyspark.sql import functions as F\n\n" + "\n".join(statements)
        code += "\n\ndisplay(df)\n"
    return Candidate(
        workflow=workflow,
        target=target,
        validation_state="scaffold" if diagnostics else "generated_unvalidated",
        translation_mode="scaffold" if diagnostics else "native",
        deployable=not diagnostics,
        definition_ready=not diagnostics,
        runtime_ready=not diagnostics and not required_bindings,
        source_sha256=graph.sha256,
        code_sha256=hashlib.sha256(code.encode()).hexdigest(),
        code=code,
        diagnostics=diagnostics,
        required_bindings=[*required_bindings, "independent semantic parity"],
    )


def _migration_scaffold(
    graph: WorkflowGraph, target: Target, diagnostics: list[str]
) -> str:
    bounded_diagnostics = diagnostics[:100]
    if len(diagnostics) > len(bounded_diagnostics):
        bounded_diagnostics.append(
            f"{len(diagnostics) - len(bounded_diagnostics)} additional diagnostics omitted"
        )
    if target == "dataflow":
        rows = ", ".join(
            "{"
            + f'{m_string("Manual implementation required")}, {m_string(diagnostic)}'
            + "}"
            for diagnostic in bounded_diagnostics
        )
        return (
            "let\n"
            "    MigrationScaffold = #table("
            '{"Status", "Diagnostic"}, '
            f"{{{rows}}})\n"
            "in\n"
            "    MigrationScaffold\n"
        )

    graph_payload = {
        "schema_version": graph.schema_version,
        "nodes": [
            {
                "id": node.id,
                "name": node.name,
                "plugin": node.plugin,
                "disabled": node.disabled,
            }
            for node in graph.nodes[:500]
        ],
        "edges": [
            {"source": source, "target": destination, "anchor": anchor}
            for source, destination, anchor in graph.edges[:1000]
        ],
        "dependencies": list(graph.dependencies),
        "truncated": len(graph.nodes) > 500 or len(graph.edges) > 1000,
    }
    return (
        "import json\n\n"
        f"migration_graph = json.loads({json.dumps(graph_payload, sort_keys=True)!r})\n"
        f"migration_diagnostics = json.loads({json.dumps(bounded_diagnostics)!r})\n\n"
        'raise RuntimeError("Migration scaffold requires implementation and parity validation")\n'
    )


Incoming = dict[str, list[tuple[str, str, str]]]
Outgoing = dict[str, list[tuple[str, str]]]


@dataclass
class _DagEmission:
    """Generated code for every node of a DAG, before Notebook/Dataflow assembly."""

    statements: list[str] = field(default_factory=list)
    references: dict[str, str] = field(default_factory=dict)
    extra_queries_by_node: dict[str, list[ExtraQuery]] = field(default_factory=dict)
    node_steps: dict[str, list[str]] = field(default_factory=dict)
    node_results: dict[str, str] = field(default_factory=dict)
    required_bindings: list[str] = field(default_factory=list)


def _compile_supported_dag(
    nodes: tuple[GraphNode, ...],
    all_nodes: tuple[GraphNode, ...],
    edges: tuple[tuple[str, str, str], ...],
    target: Target,
    source_sha256: str,
    destination_anchors: tuple[str, ...] = (),
) -> DagCompilation | None:
    if not nodes or any(node.name.casefold() not in ALTERYX_EMITTERS for node in nodes):
        return None
    by_id = {node.id: node for node in nodes}
    wiring = _dag_wiring(nodes, edges, destination_anchors)
    if wiring is None:
        return None
    incoming, outgoing = wiring
    ordered = _topological_order(nodes, incoming, outgoing)
    if ordered is None:
        return None

    variable_names: dict[str, str] = {}
    used_names: set[str] = set()
    for node in ordered:
        base_name = safe_identifier(node.label or node.name, collapse_underscores=True)
        variable_names[node.id] = unique_name(base_name, used_names, node.id)

    terminals = [node.id for node in nodes if not outgoing[node.id]]
    if not terminals:
        return None
    loaded_node_ids = {
        terminal
        for terminal in terminals
        if by_id[terminal].name.casefold() in _OUTPUT_OPERATIONS
    } or set(terminals)
    query_groups: list[DataflowQueryGroup] = []
    all_assignments: dict[str, str] = {}
    merged_into: dict[str, str] = {}
    if target == "dataflow":
        query_groups, all_assignments = _dataflow_query_groups(
            all_nodes,
            variable_names,
            source_sha256,
        )
        merged_into = _merge_plan(
            ordered, incoming, outgoing, loaded_node_ids, variable_names, all_assignments
        )
    emitted = _emit_dag_nodes(
        ordered, incoming, outgoing, variable_names, set(used_names), merged_into, target
    )
    if emitted is None or any(terminal not in emitted.references for terminal in terminals):
        return None
    if target == "notebook":
        displays = "\n".join(
            f"display({emitted.references[terminal]})" for terminal in terminals
        )
        imports = "from pyspark.sql import Window, functions as F"
        code = (
            imports + "\n\n" + "\n".join(emitted.statements) + f"\n\n{displays}\n"
        )
        return DagCompilation(code, emitted.required_bindings, [], [], [], {})
    return _dataflow_document(
        ordered,
        by_id,
        terminals,
        variable_names,
        merged_into,
        emitted,
        query_groups,
        all_assignments,
    )


def _dag_wiring(
    nodes: tuple[GraphNode, ...],
    edges: tuple[tuple[str, str, str], ...],
    destination_anchors: tuple[str, ...],
) -> tuple[Incoming, Outgoing] | None:
    """Index edges per node: incoming ``(source, origin anchor, destination anchor)``."""
    incoming: Incoming = {node.id: [] for node in nodes}
    outgoing: Outgoing = {node.id: [] for node in nodes}
    for index, (source, destination, origin_anchor) in enumerate(edges):
        if source not in incoming or destination not in incoming:
            return None
        dest_anchor = (
            destination_anchors[index] if index < len(destination_anchors) else ""
        )
        incoming[destination].append((source, origin_anchor, dest_anchor))
        outgoing[source].append((destination, origin_anchor))
    return incoming, outgoing


def _topological_order(
    nodes: tuple[GraphNode, ...], incoming: Incoming, outgoing: Outgoing
) -> list[GraphNode] | None:
    """Kahn's order, breaking ties by document order; None when the graph has a cycle."""
    by_id = {node.id: node for node in nodes}
    order_index = {node.id: index for index, node in enumerate(nodes)}
    queue = [
        (order_index[node.id], node.id)
        for node in nodes
        if not incoming[node.id]
    ]
    heapq.heapify(queue)
    ordered: list[GraphNode] = []
    remaining = {node.id: len(incoming[node.id]) for node in nodes}
    while queue:
        _, identity = heapq.heappop(queue)
        ordered.append(by_id[identity])
        for destination, _ in outgoing[identity]:
            remaining[destination] -= 1
            if remaining[destination] == 0:
                heapq.heappush(queue, (order_index[destination], destination))
    return ordered if len(ordered) == len(nodes) else None


def _merge_plan(
    ordered: list[GraphNode],
    incoming: Incoming,
    outgoing: Outgoing,
    loaded_node_ids: set[str],
    variable_names: dict[str, str],
    assignments: dict[str, str],
) -> dict[str, str]:
    """Pick Dataflow nodes folded into their single successor's query (same query group)."""
    multi_branch_nodes: set[str] = set()
    for node in ordered:
        op = node.name.casefold()
        out_anchors = {anchor.casefold() for _, anchor in outgoing[node.id]}
        if (
            (op == "filter" and "false" in out_anchors and any(a != "false" for a in out_anchors))
            or (
                op == "unique"
                and "duplicates" in out_anchors
                and any(a != "duplicates" for a in out_anchors)
            )
            or (op == "join" and len({a or "join" for a in out_anchors}) > 1)
        ):
            multi_branch_nodes.add(node.id)
    merged_into: dict[str, str] = {}
    for node in ordered:
        if (
            len(outgoing[node.id]) != 1
            or node.id in loaded_node_ids
            or node.id in multi_branch_nodes
        ):
            continue
        successor, _ = outgoing[node.id][0]
        if len(incoming[successor]) != 1 or successor in multi_branch_nodes:
            continue
        if assignments.get(variable_names[node.id]) != assignments.get(
            variable_names[successor]
        ):
            continue
        merged_into[node.id] = successor
    return merged_into


def _emit_dag_nodes(
    ordered: list[GraphNode],
    incoming: Incoming,
    outgoing: Outgoing,
    variable_names: dict[str, str],
    used_step_names: set[str],
    merged_into: dict[str, str],
    target: Target,
) -> _DagEmission | None:
    """Run each node's emitter in topological order; None when any node is unsupported."""
    emitted = _DagEmission()
    anchor_references: dict[tuple[str, str], str] = {}
    sort_fields: dict[str, list[tuple[str, str]]] = {}
    for node in ordered:
        emitter = ALTERYX_EMITTERS.get(node.name.casefold())
        in_edges = emitter.order_inputs(list(incoming[node.id])) if emitter else None
        if emitter is None or in_edges is None:
            return None
        source_ids = [src for src, _, _ in in_edges]
        sources: list[str] = []
        for src, origin_anchor, _ in in_edges:
            resolved = anchor_references.get(
                (src, origin_anchor.casefold()),
                emitted.references.get(src),
            )
            if resolved is not None:
                sources.append(resolved)
        if len(sources) != len(source_ids):
            return None
        name = variable_names[node.id]
        emission = emitter.emit_dag(
            AlteryxDagContext(
                node_id=node.id,
                name=name,
                target=target,
                sources=sources,
                source_ids=source_ids,
                outgoing_anchors=[anchor for _, anchor in outgoing[node.id]],
                used_names=used_step_names,
                ordering=sort_fields.get(source_ids[0], []) if source_ids else [],
            ),
            node,
        )
        if emission is None:
            return None
        emitted.statements.extend(emission.statements)
        emitted.references[node.id] = emission.reference
        for anchor, reference in emission.anchors.items():
            anchor_references[(node.id, anchor)] = reference
        if emission.extra_queries:
            emitted.extra_queries_by_node[node.id] = emission.extra_queries
        sort_fields[node.id] = emission.ordering
        emitted.required_bindings.extend(emission.required_bindings)
        if target == "dataflow":
            emitted.node_steps[node.id] = emission.statements
            emitted.node_results[node.id] = emission.reference
            if node.id not in merged_into:
                emitted.references[node.id] = name
    return emitted


def _dataflow_document(
    ordered: list[GraphNode],
    by_id: dict[str, GraphNode],
    terminals: list[str],
    variable_names: dict[str, str],
    merged_into: dict[str, str],
    emitted: _DagEmission,
    query_groups: list[DataflowQueryGroup],
    all_assignments: dict[str, str],
) -> DagCompilation:
    """Lay out a Dataflow Gen2 section document: one shared query per unmerged node."""
    references = emitted.references
    required_bindings = emitted.required_bindings
    loaded_outputs = [
        (variable_names[terminal], references[terminal])
        for terminal in terminals
        if by_id[terminal].name.casefold() in _OUTPUT_OPERATIONS
    ]
    explicit_destinations = bool(loaded_outputs)
    if not loaded_outputs:
        loaded_outputs = [
            (variable_names[terminal], references[terminal]) for terminal in terminals
        ]
    loaded_queries = [query_name for query_name, _ in loaded_outputs]
    source_bindings_required = any(
        binding.startswith("source_queries[") for binding in required_bindings
    )
    if explicit_destinations:
        required_bindings.extend(
            f"destinations[{query_name!r}]" for query_name in loaded_queries
        )
    anchor_steps: dict[str, list[str]] = {
        node.id: [] for node in ordered if node.id not in merged_into
    }
    for node in ordered:
        anchor_id = node.id
        while anchor_id in merged_into:
            anchor_id = merged_into[anchor_id]
        anchor_steps[anchor_id].extend(emitted.node_steps[node.id])

    query_lines = ["section Section1;"]
    definition_queries: list[str] = []
    if source_bindings_required:
        query_lines.extend(
            [
                "",
                'shared SourceBindings = error "Configure source bindings before refresh";',
            ]
        )
        definition_queries.append("SourceBindings")
    kept_queries: set[str] = set()
    for node in ordered:
        if node.id in merged_into:
            continue
        query_name = variable_names[node.id]
        kept_queries.add(query_name)
        query_lines.extend(
            [
                "",
                format_m_shared_query(
                    query_name,
                    anchor_steps[node.id],
                    emitted.node_results[node.id],
                ),
            ]
        )
        definition_queries.append(query_name)
        group_id = all_assignments.get(query_name)
        for branch_name, branch_steps, branch_result in emitted.extra_queries_by_node.get(
            node.id, []
        ):
            kept_queries.add(branch_name)
            if group_id is not None:
                all_assignments[branch_name] = group_id
            query_lines.extend(
                [
                    "",
                    format_m_shared_query(branch_name, branch_steps, branch_result),
                ]
            )
            definition_queries.append(branch_name)
    query_group_assignments = {
        query_name: group_id
        for query_name, group_id in all_assignments.items()
        if query_name in kept_queries
    }
    return DagCompilation(
        "\n".join(query_lines) + "\n",
        required_bindings,
        definition_queries,
        loaded_queries,
        query_groups,
        query_group_assignments,
    )


def _dataflow_query_groups(
    all_nodes: tuple[GraphNode, ...],
    query_names: dict[str, str],
    source_sha256: str,
) -> tuple[list[DataflowQueryGroup], dict[str, str]]:
    containers = [
        node
        for node in all_nodes
        if node.name.casefold() == "toolcontainer"
        and node.x is not None
        and node.y is not None
        and node.width is not None
        and node.height is not None
    ]
    group_ids = {
        container.id: str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"query-group:{source_sha256}:{container.id}",
            )
        )
        for container in containers
    }
    nodes_by_id = {node.id: node for node in all_nodes}
    groups: list[DataflowQueryGroup] = []
    for order, container in enumerate(containers):
        parents = [
            candidate
            for candidate in containers
            if candidate.id != container.id
            and _container_area(candidate) > _container_area(container)
            and _container_contains_container(candidate, container)
        ]
        parent = min(parents, key=_container_area, default=None)
        groups.append(
            DataflowQueryGroup(
                id=group_ids[container.id],
                name=(container.label or f"Container {container.id}")[:256],
                description=f"Migrated from Alteryx ToolContainer {container.id}",
                parent_id=group_ids[parent.id] if parent is not None else None,
                order=order,
            )
        )
    assignments: dict[str, str] = {}
    for node_id, query_name in query_names.items():
        node = nodes_by_id[node_id]
        members = [
            container
            for container in containers
            if node.x is not None
            and node.y is not None
            and _container_contains_point(container, node.x, node.y)
        ]
        if members:
            assignments[query_name] = group_ids[min(members, key=_container_area).id]
    return groups, assignments


def _container_area(node: GraphNode) -> float:
    if node.width is None or node.height is None:
        return float("inf")
    return node.width * node.height


def _container_contains_point(container: GraphNode, x: float, y: float) -> bool:
    if (
        container.x is None
        or container.y is None
        or container.width is None
        or container.height is None
    ):
        return False
    return (
        container.x <= x <= container.x + container.width
        and container.y <= y <= container.y + container.height
    )


def _container_contains_container(parent: GraphNode, child: GraphNode) -> bool:
    if (
        child.x is None
        or child.y is None
        or child.width is None
        or child.height is None
    ):
        return False
    return _container_contains_point(parent, child.x, child.y) and _container_contains_point(
        parent,
        child.x + child.width,
        child.y + child.height,
    )



def _fail_closed_m(candidate: Candidate) -> Candidate:
    """Scaffold dataflow output whose Power Query text is not lexically valid."""
    if not m_must_fail_closed(candidate.target, candidate.validation_state, candidate.code):
        return candidate
    message = M_NOT_WELL_FORMED
    return candidate.model_copy(
        update={
            "validation_state": "scaffold",
            "translation_mode": "scaffold",
            "deployable": False,
            "definition_ready": False,
            "runtime_ready": False,
            "diagnostics": [*candidate.diagnostics, message],
            "code": message,
        }
    )



def _linear_nodes(
    nodes: tuple[GraphNode, ...], edges: tuple[tuple[str, str, str], ...]
) -> list[GraphNode]:
    if not nodes or len(edges) != len(nodes) - 1:
        return []
    by_id = {node.id: node for node in nodes}
    if any(source not in by_id or target not in by_id for source, target, _ in edges):
        return []
    incoming = {target for _, target, _ in edges}
    roots = [node for node in nodes if node.id not in incoming]
    if len(roots) != 1:
        return []
    output: list[GraphNode] = []
    node = roots[0]
    while node not in output:
        output.append(node)
        outgoing = [(target, anchor) for source, target, anchor in edges if source == node.id]
        if not outgoing:
            break
        if len(outgoing) != 1 or outgoing[0][1].casefold() in {"false", "duplicates"}:
            return []
        node = by_id[outgoing[0][0]]
    return output if len(output) == len(nodes) else []
