"""Local review candidates for an explicitly bounded compiler subset."""

import hashlib
import heapq
import html
import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from xml.etree.ElementTree import Element

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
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
from etl_target_fabric.compilers.expr_ast import translate_expression_ast
from etl_target_fabric.compilers.m_literals import m_string, m_text_is_well_formed

COMPILER_VERSION = "2.4.0"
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
    """Compile review-only transformations without executing source content."""
    diagnostics: list[str] = []
    statements: list[str] = []
    required_bindings: list[str] = []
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
        diagnostics.extend(graph.execution_issues)
        if graph.dependencies:
            diagnostics.append("Macro dependencies require independent redesign")
        if any(node.disabled for node in graph.nodes):
            diagnostics.append("Disabled-branch semantics are outside compiler coverage")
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
                return _fail_closed_m(Candidate(
                    workflow=path.name,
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
                ))
            diagnostics.append("Only a supported linear or Union/CrossTab graph is native")
            if target == "dataflow":
                nodes = []
        for index, node in enumerate(nodes):
            diagnostics.extend(f"Tool {node.id}: {issue}" for issue in node.issues)
            operation = node.name.casefold()
            if _support_for(node.plugin) == "manual":
                diagnostics.append(f"Tool {node.id}: unrecognized plugin identity")
                continue
            if index == 0 and operation not in {"inputdata", "dbfileinput", "textinput"}:
                diagnostics.append("A reviewed source binding is required at the graph root")
            allowed = {
                "inputdata": {"File", "FormatSpecificOptions", "Passwords"},
                "dbfileinput": {"File", "FormatSpecificOptions", "Passwords"},
                "textinput": {"NumRows", "Fields", "Data"},
                "filter": {"Expression", "Mode", "Simple"},
                "alteryxselect": {"OrderChanged", "CommaDecimal", "SelectFields"},
                "select": {"OrderChanged", "CommaDecimal", "SelectFields"},
                "formula": {"FormulaFields"},
                "sort": {"SortInfo"},
                "sample": {"Mode", "N", "GroupFields"},
                "unique": {"UniqueFields"},
                "recordid": {"FieldName", "StartValue", "FieldType", "FieldSize", "Position"},
                "autofield": {"Fields"},
                "datetime": {"IsFrom", "InputFieldName", "Format", "OutputFieldName"},
                "regex": {
                    "Field",
                    "RegExExpression",
                    "CaseInsensitve",
                    "Method",
                    "Replace",
                    "ParseSimple",
                    "ParseComplex",
                    "Match",
                },
                "outputdata": {"File", "FormatSpecificOptions", "Passwords", "MultiFile"},
                "dbfileoutput": {"File", "FormatSpecificOptions", "Passwords", "MultiFile"},
                "browse": set(),
            }
            if operation not in allowed:
                diagnostics.append(f"Tool {node.id}: {node.name} has no compiler coverage")
                continue
            if set(node.configuration) - allowed[operation]:
                diagnostics.append(f"Tool {node.id}: unsupported configuration")
                continue
            if operation in {"inputdata", "dbfileinput"}:
                if index != 0:
                    diagnostics.append("Multiple source nodes are not supported")
                required_bindings.append(f"source_paths[{node.id!r}]")
                if target == "notebook":
                    statements.extend(
                        [
                            "source_paths = globals().get('source_paths', {})",
                            f"source_path = source_paths.get({node.id!r})",
                            f"if not source_path: raise ValueError("
                            f'"Configure source_paths[{node.id!r}] before running")',
                            "df = spark.read.option('header', True).option('inferSchema', True)"
                            ".csv(source_path)",
                        ]
                    )
                else:
                    statements.append(
                        f"    Source = Record.Field(SourceBindings, {m_string(node.id)})"
                    )
            elif operation == "textinput":
                if index != 0:
                    diagnostics.append("Multiple source nodes are not supported")
                fields, rows = _text_input(node, diagnostics)
                if target == "notebook":
                    statements.append(
                        f"df = spark.createDataFrame({rows!r}, {fields!r})"
                    )
                else:
                    m_rows = ", ".join(
                        "{" + ", ".join(_m_value(value) for value in row) + "}" for row in rows
                    )
                    columns = ", ".join(m_string(field) for field in fields)
                    statements.append(f"    Source = #table({{{columns}}}, {{{m_rows}}})")
            elif operation == "filter":
                expression = _filter_expression(node)
                translated = _translate_expression(expression, target)
                if translated is None:
                    diagnostics.append(
                        f"Tool {node.id}: unsupported filter expression {expression!r}"
                    )
                    continue
                if target == "notebook":
                    statements.append(f"df = df.filter({translated})")
                else:
                    statements.append(
                        f"    Step{index} = Table.SelectRows(Previous, each {translated})"
                    )
            elif operation in {"select", "alteryxselect"}:
                select_fields = fromstring(
                    node.configuration.get("SelectFields", "<SelectFields/>")
                )
                selected: list[str] = []
                excluded: list[str] = []
                renames: dict[str, str] = {}
                wildcard = False
                for select_field in select_fields:
                    field_name = select_field.get("field", "")
                    if (
                        set(select_field.attrib) - {"field", "selected", "rename"}
                        or select_field.get("selected") not in {"True", "False"}
                        or (
                            field_name.startswith("*")
                            and field_name != "*Unknown"
                        )
                    ):
                        diagnostics.append(f"Tool {node.id}: unsupported field-selection rules")
                    elif field_name == "*Unknown":
                        if select_field.get("rename"):
                            diagnostics.append(
                                f"Tool {node.id}: unsupported field-selection rules"
                            )
                        elif select_field.get("selected") == "True":
                            wildcard = True
                    elif select_field.get("selected") == "True":
                        selected.append(field_name)
                        if select_field.get("rename"):
                            renames[field_name] = select_field.get("rename", "")
                    else:
                        excluded.append(field_name)
                if not selected and not wildcard:
                    diagnostics.append(f"Tool {node.id}: explicit selected fields are required")
                elif wildcard:
                    if not excluded and not renames:
                        statements.append(
                            "df = df" if target == "notebook" else f"    Step{index} = Previous"
                        )
                    elif target == "notebook":
                        expr = "df"
                        if excluded:
                            expr += f".drop(*{json.dumps(excluded)})"
                        expr = _apply_pyspark_renames(expr, renames)
                        statements.append(f"df = {expr}")
                    else:
                        m_expr = "Previous"
                        if excluded:
                            dropped = ", ".join(m_string(field) for field in excluded)
                            m_expr = (
                                f"Table.RemoveColumns({m_expr}, {{{dropped}}}, "
                                "MissingField.Ignore)"
                            )
                        m_expr = _apply_m_renames(m_expr, renames, ignore_missing=True)
                        statements.append(f"    Step{index} = {m_expr}")
                elif target == "notebook":
                    expr = f"df.select(*{json.dumps(selected)})"
                    expr = _apply_pyspark_renames(expr, renames)
                    statements.append(f"df = {expr}")
                else:
                    columns = ", ".join(m_string(field) for field in selected)
                    m_expr = f"Table.SelectColumns(Previous, {{{columns}}})"
                    m_expr = _apply_m_renames(m_expr, renames, ignore_missing=False)
                    statements.append(f"    Step{index} = {m_expr}")
            elif operation == "formula":
                formula_xml = _required_configuration(node, "FormulaFields", diagnostics)
                if formula_xml is None:
                    continue
                formulas = fromstring(formula_xml)
                for formula in formulas:
                    formula_field = formula.get("field", "")
                    expression = formula.get("expression", "")
                    translated = _translate_expression(expression, target)
                    if not formula_field or translated is None:
                        diagnostics.append(
                            f"Tool {node.id}: unsupported formula {formula_field}={expression!r}"
                        )
                    elif target == "notebook":
                        statements.append(
                            f"df = df.withColumn({json.dumps(formula_field)}, {translated})"
                        )
                    else:
                        statements.append(
                            f"    Step{index}_{len(statements)} = Table.AddColumn("
                            f"Previous, {m_string(formula_field)}, each {translated})"
                        )
            elif operation == "sort":
                sort_xml = _required_configuration(node, "SortInfo", diagnostics)
                if sort_xml is None:
                    continue
                sort_fields = fromstring(sort_xml)
                specs = [
                    (sort_field.get("field", ""), sort_field.get("order", "Ascending"))
                    for sort_field in sort_fields
                ]
                if not specs or any(not name for name, _ in specs):
                    diagnostics.append(f"Tool {node.id}: invalid sort fields")
                elif target == "notebook":
                    values = ", ".join(
                        f"F.col({json.dumps(name)})."
                        f"{'desc' if order.casefold() == 'descending' else 'asc'}()"
                        for name, order in specs
                    )
                    statements.append(f"df = df.orderBy({values})")
                else:
                    values = ", ".join(
                        "{" + f"{m_string(name)}, Order."
                        f"{'Descending' if order.casefold() == 'descending' else 'Ascending'}" + "}"
                        for name, order in specs
                    )
                    statements.append(f"    Step{index} = Table.Sort(Previous, {{{values}}})")
            elif operation == "sample":
                mode, count = _text(node, "Mode"), _int_text(node, "N")
                if mode != "First" or count is None:
                    diagnostics.append(f"Tool {node.id}: only First N sampling is supported")
                elif target == "notebook":
                    statements.append(f"df = df.limit({count})")
                else:
                    statements.append(f"    Step{index} = Table.FirstN(Previous, {count})")
            elif operation == "unique":
                unique_xml = _required_configuration(node, "UniqueFields", diagnostics)
                if unique_xml is None:
                    continue
                unique_fields = fromstring(unique_xml)
                names = [unique_field.get("field", "") for unique_field in unique_fields]
                if not names or any(not name for name in names):
                    diagnostics.append(f"Tool {node.id}: invalid unique fields")
                elif target == "notebook":
                    statements.append(f"df = df.dropDuplicates({json.dumps(names)})")
                else:
                    statements.append(
                        f"    Step{index} = Table.Distinct(Previous, "
                        f"{{{', '.join(m_string(name) for name in names)}}})"
                    )
            elif operation == "recordid":
                record_field, start = _text(node, "FieldName"), _int_text(node, "StartValue")
                if not record_field or start is None:
                    diagnostics.append(f"Tool {node.id}: invalid RecordID configuration")
                elif target == "notebook":
                    statements.append(
                        "df = df.withColumn("
                        f"{json.dumps(record_field)}, "
                        f"F.monotonically_increasing_id() + {start})"
                    )
                else:
                    statements.append(
                        f"    Step{index} = Table.AddIndexColumn(Previous, "
                        f"{m_string(record_field)}, {start}, 1, Int64.Type)"
                    )
            elif operation == "autofield":
                statements.append(
                    "df = df" if target == "notebook" else f"    Step{index} = Previous"
                )
            elif operation == "datetime":
                source_field = _text(node, "InputFieldName")
                output_field = _text(node, "OutputFieldName")
                format_string = _text(node, "Format")
                if (
                    target != "notebook"
                    or _text(node, "IsFrom").casefold() != "true"
                    or not source_field
                    or not output_field
                    or not format_string
                ):
                    diagnostics.append(
                        f"Tool {node.id}: DateTime conversion is supported only in Notebook"
                    )
                else:
                    statements.append(
                        f"df = df.withColumn({json.dumps(output_field)}, "
                        f"F.to_date(F.col({json.dumps(source_field)}), "
                        f"{json.dumps(format_string)}))"
                    )
            elif operation == "regex":
                regex_xml = _required_configuration(node, "ParseComplex", diagnostics)
                if regex_xml is None:
                    continue
                regex_fields = fromstring(regex_xml)
                source_field = _text(node, "Field")
                pattern = _text(node, "RegExExpression")
                outputs = [field.get("field", "") for field in regex_fields]
                if (
                    target != "notebook"
                    or _text(node, "Method") != "ParseComplex"
                    or not source_field
                    or not pattern
                    or not outputs
                    or any(not field for field in outputs)
                ):
                    diagnostics.append(
                        f"Tool {node.id}: RegEx ParseComplex is supported only in Notebook"
                    )
                else:
                    if _text(node, "CaseInsensitve").casefold() == "true":
                        pattern = "(?i)" + pattern
                    for group, output_field in enumerate(outputs, start=1):
                        statements.append(
                            f"df = df.withColumn({json.dumps(output_field)}, "
                            f"F.regexp_extract(F.col({json.dumps(source_field)}), "
                            f"{json.dumps(pattern)}, {group}))"
                        )
            elif index != len(nodes) - 1:
                diagnostics.append("Output/Browse must be terminal")
        if diagnostics:
            code = _migration_scaffold(graph, target, diagnostics)
            required_bindings.append("manual implementation for unsupported Alteryx semantics")
        else:
            code = ""
            if target == "notebook":
                code = (
                    "from pyspark.sql import functions as F\n\n"
                    + "\n".join(statements)
                    + "\n\ndisplay(df)\n"
                )
            else:
                previous = "Source"
                normalized: list[str] = []
                for statement in statements:
                    statement = re.sub(r"\bPrevious\b", previous, statement, count=1)
                    previous = statement.strip().split(" =", 1)[0]
                    normalized.append(statement)
                code = (
                    "let\n"
                    + (
                        '    SourceBindings = error "Configure source bindings before refresh",\n'
                        if required_bindings
                        else ""
                    )
                    + ",\n".join(normalized)
                    + f"\nin\n    {previous}\n"
                )
        return _fail_closed_m(Candidate(
            workflow=path.name,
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
        ))
    except WorkflowParseError as error:
        return Candidate(
            workflow=path.name,
            target=target,
            validation_state="blocked",
            source_sha256="",
            code_sha256=hashlib.sha256(b"").hexdigest(),
            diagnostics=[str(error)],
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


def _compile_supported_dag(
    nodes: tuple[GraphNode, ...],
    all_nodes: tuple[GraphNode, ...],
    edges: tuple[tuple[str, str, str], ...],
    target: Target,
    source_sha256: str,
    destination_anchors: tuple[str, ...] = (),
) -> DagCompilation | None:
    allowed = {
        "alteryxselect",
        "appendfields",
        "datetime",
        "dbfileinput",
        "filter",
        "inputdata",
        "textinput",
        "formula",
        "join",
        "multirowformula",
        "recordid",
        "regex",
        "sample",
        "select",
        "sort",
        "summarize",
        "transpose",
        "union",
        "unique",
        "crosstab",
        "autofield",
        "outputdata",
        "dbfileoutput",
        "browse",
    }
    if not nodes or any(node.name.casefold() not in allowed for node in nodes):
        return None
    by_id = {node.id: node for node in nodes}
    incoming: dict[str, list[tuple[str, str, str]]] = {node.id: [] for node in nodes}
    outgoing: dict[str, list[tuple[str, str]]] = {node.id: [] for node in nodes}
    for index, (source, destination, origin_anchor) in enumerate(edges):
        if source not in by_id or destination not in by_id:
            return None
        dest_anchor = (
            destination_anchors[index] if index < len(destination_anchors) else ""
        )
        incoming[destination].append((source, origin_anchor, dest_anchor))
        outgoing[source].append((destination, origin_anchor))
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
    if len(ordered) != len(nodes):
        return None

    variable_names: dict[str, str] = {}
    used_names: set[str] = set()
    for node in ordered:
        base_name = _python_variable(node.label or node.name)
        variable_name = base_name
        if variable_name in used_names:
            variable_name = f"{base_name}_{node.id}"
        used_names.add(variable_name)
        variable_names[node.id] = variable_name

    terminals = [node.id for node in nodes if not outgoing[node.id]]
    if not terminals:
        return None
    output_operations = {"outputdata", "dbfileoutput", "browse"}
    loaded_node_ids = {
        terminal
        for terminal in terminals
        if by_id[terminal].name.casefold() in output_operations
    } or set(terminals)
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
    query_groups: list[DataflowQueryGroup] = []
    all_assignments: dict[str, str] = {}
    merged_into: dict[str, str] = {}
    if target == "dataflow":
        query_groups, all_assignments = _dataflow_query_groups(
            all_nodes,
            variable_names,
            source_sha256,
        )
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
            if all_assignments.get(variable_names[node.id]) != all_assignments.get(
                variable_names[successor]
            ):
                continue
            merged_into[node.id] = successor

    used_step_names = set(used_names)
    statements: list[str] = []
    references: dict[str, str] = {}
    anchor_references: dict[tuple[str, str], str] = {}
    extra_queries_by_node: dict[str, list[tuple[str, list[str], str]]] = {}
    sort_fields: dict[str, list[tuple[str, str]]] = {}
    node_steps: dict[str, list[str]] = {}
    node_results: dict[str, str] = {}
    required_bindings: list[str] = []
    diagnostics: list[str] = []
    for node in ordered:
        statement_start = len(statements)
        operation = node.name.casefold()
        in_edges = list(incoming[node.id])
        if operation == "join":
            dest_anchors = [dest_anchor.casefold() for _, _, dest_anchor in in_edges]
            if any(dest_anchors):
                if sorted(dest_anchors) != ["left", "right"]:
                    return None
                in_edges = [in_edges[dest_anchors.index(side)] for side in ("left", "right")]
        source_ids = [src for src, _, _ in in_edges]
        sources: list[str] = []
        for src, origin_anchor, _ in in_edges:
            resolved = anchor_references.get(
                (src, origin_anchor.casefold()),
                references.get(src),
            )
            if resolved is not None:
                sources.append(resolved)
        if len(sources) != len(source_ids):
            return None
        name = variable_names[node.id]
        if operation == "textinput":
            if sources:
                return None
            fields, rows = _text_input(node, diagnostics)
            if diagnostics:
                return None
            if target == "notebook":
                statements.append(
                    f"{name} = spark.createDataFrame({rows!r}, {fields!r})"
                )
            else:
                columns = ", ".join(m_string(field) for field in fields)
                m_rows = ", ".join(
                    "{" + ", ".join(_m_value(value) for value in row) + "}"
                    for row in rows
                )
                statements.append(f"    {name} = #table({{{columns}}}, {{{m_rows}}})")
            references[node.id] = name
        elif operation in {"dbfileinput", "inputdata"}:
            if sources:
                return None
            if target == "notebook":
                statements.extend(
                    [
                        "source_paths = globals().get('source_paths', {})",
                        f"{name}_Path = source_paths.get({node.id!r})",
                        f"if not {name}_Path: raise ValueError("
                        f'"Configure source_paths[{node.id!r}] before running")',
                        f"{name} = spark.read.option('header', True)."
                        f"option('inferSchema', True).csv({name}_Path)",
                    ]
                )
            else:
                statements.append(
                    f"    {name} = Record.Field(SourceBindings, {m_string(node.id)})"
                )
            references[node.id] = name
            required_bindings.append(
                f"source_paths[{node.id!r}]"
                if target == "notebook"
                else f"source_queries[{node.id!r}]"
            )
        elif operation == "formula":
            if len(sources) != 1:
                return None
            formulas = fromstring(node.configuration.get("FormulaFields", "<FormulaFields/>"))
            if not list(formulas):
                return None
            current = sources[0]
            for formula_index, formula in enumerate(formulas, start=1):
                field = formula.get("field", "")
                translated = _translate_expression(formula.get("expression", ""), target)
                if not field or translated is None:
                    return None
                step = (
                    name
                    if len(formulas) == 1
                    else _unique_step_name(
                        f"{name}_{formula_index}", used_step_names, node.id
                    )
                )
                if target == "notebook":
                    statements.append(
                        f"{step} = {current}.withColumn({json.dumps(field)}, {translated})"
                    )
                else:
                    statements.append(
                        f"    {step} = Table.AddColumn("
                        f"{current}, {m_string(field)}, each {translated})"
                    )
                current = step
            references[node.id] = current
            sort_fields[node.id] = sort_fields.get(source_ids[0], [])
        elif operation in {"select", "alteryxselect"}:
            if len(sources) != 1:
                return None
            select_fields = fromstring(
                node.configuration.get("SelectFields", "<SelectFields/>")
            )
            if any(
                set(field.attrib) - {"field", "selected", "rename"}
                or field.get("selected") not in {"True", "False"}
                or (
                    field.get("field", "").startswith("*")
                    and field.get("field") != "*Unknown"
                )
                or (field.get("field") == "*Unknown" and field.get("rename"))
                for field in select_fields
            ):
                return None
            selected = [
                field.get("field", "")
                for field in select_fields
                if field.get("selected") == "True"
                and field.get("field") not in {"*Unknown", ""}
            ]
            excluded = [
                field.get("field", "")
                for field in select_fields
                if field.get("selected") == "False"
                and field.get("field") not in {"*Unknown", ""}
            ]
            renames = {
                field.get("field", ""): field.get("rename", "")
                for field in select_fields
                if field.get("selected") == "True"
                and field.get("field") not in {"*Unknown", ""}
                and field.get("rename")
            }
            wildcard = any(
                field.get("field") == "*Unknown" and field.get("selected") == "True"
                for field in select_fields
            )
            if wildcard:
                if not excluded and not renames:
                    if target == "notebook":
                        statements.append(f"{name} = {sources[0]}")
                    references[node.id] = sources[0]
                elif target == "notebook":
                    expr = sources[0]
                    if excluded:
                        expr += f".drop(*{json.dumps(excluded)})"
                    expr = _apply_pyspark_renames(expr, renames)
                    statements.append(f"{name} = {expr}")
                    references[node.id] = name
                else:
                    m_expr = sources[0]
                    if excluded:
                        dropped = ", ".join(m_string(field) for field in excluded)
                        m_expr = (
                            f"Table.RemoveColumns({m_expr}, {{{dropped}}}, "
                            "MissingField.Ignore)"
                        )
                    m_expr = _apply_m_renames(m_expr, renames, ignore_missing=True)
                    statements.append(f"    {name} = {m_expr}")
                    references[node.id] = name
            elif selected:
                if target == "notebook":
                    expr = f"{sources[0]}.select(*{json.dumps(selected)})"
                    expr = _apply_pyspark_renames(expr, renames)
                    statements.append(f"{name} = {expr}")
                else:
                    columns = ", ".join(m_string(field) for field in selected)
                    m_expr = f"Table.SelectColumns({sources[0]}, {{{columns}}})"
                    m_expr = _apply_m_renames(m_expr, renames, ignore_missing=False)
                    statements.append(f"    {name} = {m_expr}")
                references[node.id] = name
            else:
                return None
            sort_fields[node.id] = sort_fields.get(source_ids[0], [])
        elif operation == "filter":
            if len(sources) != 1:
                return None
            translated = _translate_expression(_filter_expression(node), target)
            if translated is None:
                return None
            out_anchors = {anchor.casefold() for _, anchor in outgoing[node.id]}
            need_true = not out_anchors or any(a != "false" for a in out_anchors)
            need_false = "false" in out_anchors
            false_expr = (
                f"~F.coalesce({translated}, F.lit(False))"
                if target == "notebook"
                else f"not (({translated}) = true)"
            )
            if need_true:
                if target == "notebook":
                    statements.append(f"{name} = {sources[0]}.filter({translated})")
                else:
                    statements.append(
                        f"    {name} = Table.SelectRows({sources[0]}, each {translated})"
                    )
                references[node.id] = name
                anchor_references[(node.id, "true")] = name
                if need_false:
                    false_name = _unique_step_name(f"{name}_false", used_step_names, node.id)
                    if target == "notebook":
                        statements.append(f"{false_name} = {sources[0]}.filter({false_expr})")
                    else:
                        extra_queries_by_node.setdefault(node.id, []).append(
                            (
                                false_name,
                                [
                                    f"{false_name} = Table.SelectRows("
                                    f"{sources[0]}, each {false_expr})"
                                ],
                                false_name,
                            )
                        )
                    anchor_references[(node.id, "false")] = false_name
            else:
                if target == "notebook":
                    statements.append(f"{name} = {sources[0]}.filter({false_expr})")
                else:
                    statements.append(
                        f"    {name} = Table.SelectRows({sources[0]}, each {false_expr})"
                    )
                references[node.id] = name
                anchor_references[(node.id, "false")] = name
            sort_fields[node.id] = sort_fields.get(source_ids[0], [])
        elif operation == "unique":
            if len(sources) != 1:
                return None
            unique_fields = [
                field.get("field", "")
                for field in fromstring(
                    node.configuration.get("UniqueFields", "<UniqueFields/>")
                )
            ]
            if not unique_fields or any(not field for field in unique_fields):
                return None
            out_anchors = {anchor.casefold() for _, anchor in outgoing[node.id]}
            need_unique = not out_anchors or any(a != "duplicates" for a in out_anchors)
            need_dups = "duplicates" in out_anchors
            unique_columns = ", ".join(m_string(field) for field in unique_fields)

            def _emit_duplicates(
                step_name: str,
                into_list: list[str],
                *,
                src: str = sources[0],
                fields: list[str] = unique_fields,
                cols_m: str = unique_columns,
                nid: str = node.id,
            ) -> None:
                if target == "notebook":
                    into_list.append(
                        f"{step_name} = {src}.withColumn('__dup_rn', "
                        f"F.row_number().over(Window.partitionBy(*{json.dumps(fields)})"
                        ".orderBy(F.monotonically_increasing_id())))"
                        ".filter(F.col('__dup_rn') > 1).drop('__dup_rn')"
                    )
                else:
                    grouped = _unique_step_name(f"{step_name}_Grouped", used_step_names, nid)
                    rows_field = m_string("__rows")
                    into_list.extend(
                        [
                            f"    {grouped} = Table.Group({src}, {{{cols_m}}}, "
                            f"{{{{{rows_field}, each Table.Skip(_, 1), type table}}}})",
                            f"    {step_name} = Table.Combine("
                            f"Table.Column({grouped}, {rows_field}))",
                        ]
                    )

            if need_unique and need_dups and target == "notebook":
                ranked_name = _unique_step_name(f"{name}_ranked", used_step_names, node.id)
                dup_name = _unique_step_name(f"{name}_duplicates", used_step_names, node.id)
                statements.extend(
                    [
                        f"{ranked_name} = {sources[0]}.withColumn('__dup_rn', "
                        f"F.row_number().over(Window.partitionBy(*{json.dumps(unique_fields)})"
                        ".orderBy(F.monotonically_increasing_id())))",
                        f"{name} = {ranked_name}.filter(F.col('__dup_rn') == 1).drop('__dup_rn')",
                        f"{dup_name} = {ranked_name}.filter(F.col('__dup_rn') > 1)"
                        ".drop('__dup_rn')",
                    ]
                )
                references[node.id] = name
                anchor_references[(node.id, "unique")] = name
                anchor_references[(node.id, "duplicates")] = dup_name
            elif need_unique:
                if target == "notebook":
                    statements.append(
                        f"{name} = {sources[0]}.dropDuplicates({json.dumps(unique_fields)})"
                    )
                else:
                    statements.append(
                        f"    {name} = Table.Distinct("
                        f"{sources[0]}, {{{unique_columns}}})"
                    )
                references[node.id] = name
                anchor_references[(node.id, "unique")] = name
                if need_dups:
                    dup_name = _unique_step_name(f"{name}_duplicates", used_step_names, node.id)
                    dup_steps: list[str] = []
                    _emit_duplicates(dup_name, dup_steps)
                    extra_queries_by_node.setdefault(node.id, []).append(
                        (dup_name, dup_steps, dup_name)
                    )
                    anchor_references[(node.id, "duplicates")] = dup_name
            else:
                _emit_duplicates(name, statements)
                references[node.id] = name
                anchor_references[(node.id, "duplicates")] = name
        elif operation == "recordid":
            if len(sources) != 1:
                return None
            field = _text(node, "FieldName")
            start = _int_text(node, "StartValue")
            if not field or start is None:
                return None
            if target == "notebook":
                statements.append(
                    f"{name} = {sources[0]}.withColumn("
                    f"{json.dumps(field)}, F.monotonically_increasing_id() + {start})"
                )
            else:
                statements.append(
                    f"    {name} = Table.AddIndexColumn("
                    f"{sources[0]}, {m_string(field)}, {start}, 1, Int64.Type)"
                )
            references[node.id] = name
        elif operation == "sample":
            if len(sources) != 1:
                return None
            count = _int_text(node, "N")
            if _text(node, "Mode") != "First" or count is None:
                return None
            statements.append(
                f"{name} = {sources[0]}.limit({count})"
                if target == "notebook"
                else f"    {name} = Table.FirstN({sources[0]}, {count})"
            )
            references[node.id] = name
        elif operation == "datetime":
            if len(sources) != 1:
                return None
            source_field = _text(node, "InputFieldName")
            output_field = _text(node, "OutputFieldName")
            format_string = _text(node, "Format")
            if (
                _text(node, "IsFrom").casefold() != "true"
                or not source_field
                or not output_field
                or not format_string
            ):
                return None
            if target == "notebook":
                statements.append(
                    f"{name} = {sources[0]}.withColumn("
                    f"{json.dumps(output_field)}, "
                    f"F.to_date(F.col({json.dumps(source_field)}), "
                    f"{json.dumps(format_string)}))"
                )
            else:
                statements.append(
                    f"    {name} = Table.AddColumn("
                    f"{sources[0]}, {m_string(output_field)}, each "
                    f"Date.FromText(Text.From(Record.Field(_, "
                    f"{m_string(source_field)})), "
                    f"[Format = {m_string(format_string)}]), type date)"
                )
            references[node.id] = name
        elif operation == "regex":
            if len(sources) != 1:
                return None
            source_field = _text(node, "Field")
            pattern = _text(node, "RegExExpression")
            outputs = [
                field.get("field", "")
                for field in fromstring(
                    node.configuration.get("ParseComplex", "<ParseComplex/>")
                )
            ]
            if (
                _text(node, "Method") != "ParseComplex"
                or not source_field
                or not pattern
                or not outputs
                or any(not output for output in outputs)
            ):
                return None
            case_insensitive = _text(node, "CaseInsensitve").casefold() == "true"
            if case_insensitive:
                pattern = "(?i)" + pattern
            current = sources[0]
            if target == "notebook":
                for group, output in enumerate(outputs, start=1):
                    step = name if group == len(outputs) else f"{name}_{group}"
                    statements.append(
                        f"{step} = {current}.withColumn("
                        f"{json.dumps(output)}, "
                        f"F.regexp_extract(F.col({json.dumps(source_field)}), "
                        f"{json.dumps(pattern)}, {group}))"
                    )
                    current = step
            elif pattern.removeprefix("(?i)") == "([A-Z]+)-([0-9]+)" and len(outputs) == 2:
                source_value = (
                    f"Text.Upper(Text.From(Record.Field(_, {m_string(source_field)})))"
                    if case_insensitive
                    else f"Text.From(Record.Field(_, {m_string(source_field)}))"
                )
                first_step = _unique_step_name(f"{name}_1", used_step_names, node.id)
                statements.extend(
                    [
                        f"    {first_step} = Table.AddColumn("
                        f"{current}, {m_string(outputs[0])}, each "
                        f"Text.BeforeDelimiter({source_value}, {m_string('-')}), "
                        "type text)",
                        f"    {name} = Table.AddColumn("
                        f"{first_step}, {m_string(outputs[1])}, each "
                        f"Text.AfterDelimiter({source_value}, {m_string('-')}), "
                        "type text)",
                    ]
                )
                current = name
            else:
                return None
            references[node.id] = current
        elif operation == "sort":
            if len(sources) != 1:
                return None
            specs = [
                (field.get("field", ""), field.get("order", "Ascending"))
                for field in fromstring(node.configuration.get("SortInfo", "<SortInfo/>"))
            ]
            if not specs or any(not field for field, _ in specs):
                return None
            if target == "notebook":
                expressions = ", ".join(
                    f"F.col({json.dumps(field)})."
                    f"{'desc' if order.casefold() == 'descending' else 'asc'}()"
                    for field, order in specs
                )
                statements.append(f"{name} = {sources[0]}.orderBy({expressions})")
            else:
                values = ", ".join(
                    "{" + f"{m_string(field)}, Order."
                    f"{'Descending' if order.casefold() == 'descending' else 'Ascending'}" + "}"
                    for field, order in specs
                )
                statements.append(f"    {name} = Table.Sort({sources[0]}, {{{values}}})")
            references[node.id] = name
            sort_fields[node.id] = specs
        elif operation == "multirowformula":
            if len(sources) != 1:
                return None
            output_field = _text(node, "CreateField_Name")
            expression = html.unescape(html.unescape(_text(node, "Expression")))
            group_fields = [
                field.get("field", "")
                for field in fromstring(
                    node.configuration.get("GroupByFields", "<GroupByFields/>")
                )
            ]
            match = re.fullmatch(
                rf"\[Row-1:{re.escape(output_field)}\]\s*\+\s*\[([^\]]+)\]",
                expression,
            )
            ordering = sort_fields.get(source_ids[0], [])
            if (
                not output_field
                or not match
                or not group_fields
                or any(not field for field in group_fields)
                or not ordering
            ):
                return None
            if target == "notebook":
                order_expressions = ", ".join(
                    f"F.col({json.dumps(field)})."
                    f"{'desc' if order.casefold() == 'descending' else 'asc'}()"
                    for field, order in ordering
                )
                window = (
                    f"Window.partitionBy(*{json.dumps(group_fields)})."
                    f"orderBy({order_expressions})."
                    "rowsBetween(Window.unboundedPreceding, Window.currentRow)"
                )
                statements.append(
                    f"{name} = {sources[0]}.withColumn("
                    f"{json.dumps(output_field)}, "
                    f"F.sum(F.col({json.dumps(match.group(1))}).cast('double')).over({window}))"
                )
            else:
                grouped = _unique_step_name(f"{name}_Grouped", used_step_names, node.id)
                grouped_columns = ", ".join(
                    m_string(field) for field in group_fields
                )
                value_field = m_string(match.group(1))
                row_index = m_string("__row_index")
                rows_field = m_string("__rows")
                statements.extend(
                    [
                        f"    {grouped} = Table.Group("
                        f"{sources[0]}, {{{grouped_columns}}}, "
                        "{{"
                        f"{{{rows_field}, (groupTable) => let "
                        f"Indexed = Table.AddIndexColumn(groupTable, {row_index}, "
                        "0, 1, Int64.Type), "
                        f"Running = Table.AddColumn(Indexed, {m_string(output_field)}, "
                        f"each List.Sum(List.FirstN(Table.Column(Indexed, {value_field}), "
                        f"Record.Field(_, {row_index}) + 1)), type number) "
                        f"in Table.RemoveColumns(Running, {{{row_index}}}), type table}}"
                        "}})",
                        f"    {name} = Table.Combine(Table.Column({grouped}, {rows_field}))",
                    ]
                )
            references[node.id] = name
            sort_fields[node.id] = ordering
        elif operation == "summarize":
            if len(sources) != 1:
                return None
            summary_fields = list(
                fromstring(
                    node.configuration.get("SummarizeFields", "<SummarizeFields/>")
                )
            )
            groups = [
                field.get("field", "")
                for field in summary_fields
                if field.get("action") == "GroupBy"
            ]
            aggregations = [
                (
                    field.get("action", ""),
                    field.get("field", ""),
                    field.get("rename", ""),
                )
                for field in summary_fields
                if field.get("action") != "GroupBy"
            ]
            supported_summary_actions = {
                "Sum",
                "Count",
                "Avg",
                "Min",
                "Max",
                "CountDistinct",
            }
            if (
                any(not field for field in groups)
                or not aggregations
                or any(
                    action not in supported_summary_actions or not field or not rename
                    for action, field, rename in aggregations
                )
            ):
                return None
            if target == "notebook":
                agg_exprs = []
                for action, field, rename in aggregations:
                    col = f"F.col({json.dumps(field)})"
                    if action == "Sum":
                        fn = f"F.sum({col}.cast('double'))"
                    elif action == "Count":
                        fn = f"F.count({col})"
                    elif action == "Avg":
                        fn = f"F.avg({col}.cast('double'))"
                    elif action == "Min":
                        fn = f"F.min({col})"
                    elif action == "Max":
                        fn = f"F.max({col})"
                    else:
                        fn = f"F.countDistinct({col})"
                    agg_exprs.append(f"{fn}.alias({json.dumps(rename)})")
                values = ", ".join(agg_exprs)
                if groups:
                    statements.append(
                        f"{name} = {sources[0]}.groupBy(*{json.dumps(groups)}).agg({values})"
                    )
                else:
                    statements.append(f"{name} = {sources[0]}.agg({values})")
            else:
                m_aggs = []
                for action, field, rename in aggregations:
                    if action == "Sum":
                        body = f"List.Sum(List.Transform([{field}], Number.From)), type number"
                    elif action == "Count":
                        body = "Table.RowCount(_), type number"
                    elif action == "Avg":
                        body = (
                            f"List.Average(List.Transform([{field}], Number.From)), type number"
                        )
                    elif action == "Min":
                        body = f"List.Min([{field}]), type any"
                    elif action == "Max":
                        body = f"List.Max([{field}]), type any"
                    else:
                        body = f"List.Count(List.Distinct([{field}])), type number"
                    m_aggs.append("{" + f"{m_string(rename)}, each {body}" + "}")
                values = ", ".join(m_aggs)
                statements.append(
                    f"    {name} = Table.Group("
                    f"{sources[0]}, "
                    f"{{{', '.join(m_string(field) for field in groups)}}}, "
                    f"{{{values}}})"
                )
            references[node.id] = name
        elif operation == "join":
            if len(sources) != 2:
                return None
            join_info = fromstring(
                node.configuration.get("JoinInfo", "<Repeated/>")
            )
            join_sides = list(join_info)
            side_names = [info.get("connection", "").casefold() for info in join_sides]
            if any(side_names):
                if sorted(side_names) != ["left", "right"]:
                    return None
                join_sides = [
                    join_sides[side_names.index(side)] for side in ("left", "right")
                ]
            key_sets = [
                [field.get("field", "") for field in info]
                for info in join_sides
            ]
            join_mode = _text(node, "JoinMode").casefold()
            outgoing_anchors = {
                anchor.casefold()
                for _, anchor in outgoing[node.id]
                if anchor
            }
            if (
                (join_mode and join_mode != "inner")
                or not outgoing_anchors.issubset({"join", "left", "right"})
                or len(key_sets) != 2
                or any(not keys or any(not key for key in keys) for keys in key_sets)
                or len(key_sets[0]) != len(key_sets[1])
            ):
                return None
            need_join = not outgoing_anchors or "join" in outgoing_anchors
            need_left = "left" in outgoing_anchors
            need_right = "right" in outgoing_anchors
            selection_xml = node.configuration.get("SelectConfiguration")
            selection: Element | None = None
            selected_expression: str | None = None
            inner_result_name = name
            if need_join and selection_xml is not None:
                selection_root = fromstring(selection_xml)
                configurations = selection_root.findall("Configuration")
                if (
                    len(configurations) == 1
                    and configurations[0].get("outputConnection", "Join") == "Join"
                ):
                    selection = configurations[0].find("SelectFields")
                inner_result_name = _unique_step_name(f"{name}_Raw", used_step_names, node.id)
                if selection is not None:
                    selected_expression = _join_selection_expression(
                        selection, inner_result_name, target
                    )
                if selected_expression is None:
                    return None

            left_keys_m = ", ".join(m_string(field) for field in key_sets[0])
            right_keys_m = ", ".join(m_string(field) for field in key_sets[1])

            def _emit_join_anti(
                step_name: str,
                primary_src: str,
                other_src: str,
                primary_keys: list[str],
                other_keys: list[str],
                primary_keys_m: str,
                other_keys_m: str,
                temp_col: str,
                into_list: list[str],
                *,
                nid: str = node.id,
            ) -> None:
                if target == "notebook":
                    cond = " & ".join(
                        f"({primary_src}[{json.dumps(pk)}] == {other_src}[{json.dumps(ok)}])"
                        for pk, ok in zip(primary_keys, other_keys, strict=True)
                    )
                    into_list.append(
                        f"{step_name} = {primary_src}.join({other_src}, {cond}, 'left_anti')"
                    )
                else:
                    anti_joined = _unique_step_name(
                        f"{step_name}_Anti", used_step_names, nid
                    )
                    into_list.extend(
                        [
                            f"    {anti_joined} = Table.NestedJoin("
                            f"{primary_src}, {{{primary_keys_m}}}, {other_src}, "
                            f"{{{other_keys_m}}}, {m_string(temp_col)}, JoinKind.LeftAnti)",
                            f"    {step_name} = Table.RemoveColumns("
                            f"{anti_joined}, {{{m_string(temp_col)}}})",
                        ]
                    )

            primary_emitted = False
            if need_join:
                explicit_right_fields = (
                    sorted(
                        {
                            field.get("field", "")
                            for field in selection
                            if field.get("field", "").startswith("Right_")
                            or field.get("input") == "Right_"
                        }
                    )
                    if selection is not None
                    else []
                )
                unrenamed_right_fields = (
                    sorted(
                        {
                            field.get("field", "")
                            for field in selection
                            if field.get("selected") == "True"
                            and field.get("input") == "Right_"
                            and field.get("field", "").startswith("Right_")
                            and not field.get("rename")
                        }
                    )
                    if selection is not None
                    else []
                )
                if target == "notebook":
                    if selection is not None:
                        left_cols_var = _unique_step_name(
                            f"{name}_LeftCols", used_step_names, node.id
                        )
                        right_map_var = _unique_step_name(
                            f"{name}_RightMap", used_step_names, node.id
                        )
                        right_source = _unique_step_name(
                            f"{name}_Right", used_step_names, node.id
                        )
                        statements.extend(
                            [
                                f"{left_cols_var} = set({sources[0]}.columns)",
                                f"{right_map_var} = {{c: ('Right_' + c if (c in {left_cols_var} "
                                f"or ('Right_' + c) in {explicit_right_fields!r}) else c) "
                                f"for c in {sources[1]}.columns}}",
                                f"{right_source} = {sources[1]}.toDF("
                                f"*[{right_map_var}[c] for c in {sources[1]}.columns])",
                            ]
                        )
                        conditions = " & ".join(
                            f"({sources[0]}[{json.dumps(left)}] == "
                            f"{right_source}[{right_map_var}[{json.dumps(right)}]])"
                            for left, right in zip(key_sets[0], key_sets[1], strict=True)
                        )
                        drops = ""
                    else:
                        left_cols_var = ""
                        right_source = sources[1]
                        conditions = " & ".join(
                            f"({sources[0]}[{json.dumps(left)}] == "
                            f"{right_source}[{json.dumps(right)}])"
                            for left, right in zip(key_sets[0], key_sets[1], strict=True)
                        )
                        drops = "".join(
                            f".drop({sources[1]}[{json.dumps(right)}])" for right in key_sets[1]
                        )
                    statements.append(
                        f"{inner_result_name} = {sources[0]}.join("
                        f"{right_source}, {conditions}, 'inner'){drops}"
                    )
                else:
                    left_cols_var = ""
                    joined = _unique_step_name(f"{name}_Joined", used_step_names, node.id)
                    right_columns = _unique_step_name(
                        f"{name}_RightColumns", used_step_names, node.id
                    )
                    output_columns = _unique_step_name(
                        f"{name}_OutputColumns", used_step_names, node.id
                    )
                    explicit_m = ", ".join(m_string(f) for f in explicit_right_fields)
                    statements.extend(
                        [
                            f"    {joined} = Table.NestedJoin("
                            f"{sources[0]}, {{{left_keys_m}}}, {sources[1]}, "
                            f"{{{right_keys_m}}}, {m_string('__right')}, JoinKind.Inner)",
                            (
                                f"    {right_columns} = Table.ColumnNames({sources[1]})"
                                if selection is not None
                                else f"    {right_columns} = List.RemoveItems("
                                f"Table.ColumnNames({sources[1]}), {{{right_keys_m}}})"
                            ),
                            (
                                f"    {output_columns} = List.Transform("
                                f"{right_columns}, each if List.Contains("
                                f"Table.ColumnNames({sources[0]}), _) or List.Contains("
                                f'{{{explicit_m}}}, "Right_" & _) then "Right_" & _ else _)'
                                if selection is not None
                                else f"    {output_columns} = List.Transform("
                                f"{right_columns}, each if List.Contains("
                                f"Table.ColumnNames({sources[0]}), _) then _ & "
                                f"{m_string('_Right')} else _)"
                            ),
                            f"    {inner_result_name} = Table.ExpandTableColumn("
                            f"{joined}, {m_string('__right')}, "
                            f"{right_columns}, {output_columns})",
                        ]
                    )
                if selected_expression is not None:
                    if unrenamed_right_fields:
                        selected_step = _unique_step_name(
                            f"{name}_Selected", used_step_names, node.id
                        )
                        if target == "notebook":
                            statements.extend(
                                [
                                    f"{selected_step} = {selected_expression}",
                                    f"{name} = {selected_step}.toDF(*["
                                    f"(c[6:] if (c in {unrenamed_right_fields!r} "
                                    f"and c[6:] not in {left_cols_var}) else c) "
                                    f"for c in {selected_step}.columns])",
                                ]
                            )
                        else:
                            unrenamed_m = ", ".join(
                                m_string(f) for f in unrenamed_right_fields
                            )
                            restore_pairs = _unique_step_name(
                                f"{name}_RestoreRight", used_step_names, node.id
                            )
                            statements.extend(
                                [
                                    f"    {selected_step} = {selected_expression}",
                                    f"    {restore_pairs} = List.Transform("
                                    f"List.Select({{{unrenamed_m}}}, "
                                    f"each not List.Contains(Table.ColumnNames({sources[0]}), "
                                    "Text.Range(_, 6))), each {_, Text.Range(_, 6)})",
                                    f"    {name} = Table.RenameColumns("
                                    f"{selected_step}, {restore_pairs}, MissingField.Ignore)",
                                ]
                            )
                    else:
                        statements.append(
                            f"{name} = {selected_expression}"
                            if target == "notebook"
                            else f"    {name} = {selected_expression}"
                        )
                references[node.id] = name
                anchor_references[(node.id, "join")] = name
                primary_emitted = True

            if need_left:
                if not primary_emitted:
                    _emit_join_anti(
                        name,
                        sources[0],
                        sources[1],
                        key_sets[0],
                        key_sets[1],
                        left_keys_m,
                        right_keys_m,
                        "__right",
                        statements,
                    )
                    references[node.id] = name
                    anchor_references[(node.id, "left")] = name
                    primary_emitted = True
                else:
                    left_name = _unique_step_name(f"{name}_left", used_step_names, node.id)
                    if target == "notebook":
                        _emit_join_anti(
                            left_name,
                            sources[0],
                            sources[1],
                            key_sets[0],
                            key_sets[1],
                            left_keys_m,
                            right_keys_m,
                            "__right",
                            statements,
                        )
                    else:
                        left_steps: list[str] = []
                        _emit_join_anti(
                            left_name,
                            sources[0],
                            sources[1],
                            key_sets[0],
                            key_sets[1],
                            left_keys_m,
                            right_keys_m,
                            "__right",
                            left_steps,
                        )
                        extra_queries_by_node.setdefault(node.id, []).append(
                            (left_name, left_steps, left_name)
                        )
                    anchor_references[(node.id, "left")] = left_name

            if need_right:
                if not primary_emitted:
                    _emit_join_anti(
                        name,
                        sources[1],
                        sources[0],
                        key_sets[1],
                        key_sets[0],
                        right_keys_m,
                        left_keys_m,
                        "__left",
                        statements,
                    )
                    references[node.id] = name
                    anchor_references[(node.id, "right")] = name
                    primary_emitted = True
                else:
                    right_name = _unique_step_name(f"{name}_right", used_step_names, node.id)
                    if target == "notebook":
                        _emit_join_anti(
                            right_name,
                            sources[1],
                            sources[0],
                            key_sets[1],
                            key_sets[0],
                            right_keys_m,
                            left_keys_m,
                            "__left",
                            statements,
                        )
                    else:
                        right_steps: list[str] = []
                        _emit_join_anti(
                            right_name,
                            sources[1],
                            sources[0],
                            key_sets[1],
                            key_sets[0],
                            right_keys_m,
                            left_keys_m,
                            "__left",
                            right_steps,
                        )
                        extra_queries_by_node.setdefault(node.id, []).append(
                            (right_name, right_steps, right_name)
                        )
                    anchor_references[(node.id, "right")] = right_name
        elif operation == "appendfields":
            if target != "notebook" or len(sources) != 2:
                return None
            statements.append(f"{name} = {sources[0]}.crossJoin({sources[1]})")
            references[node.id] = name
        elif operation == "transpose":
            if target != "notebook" or len(sources) != 1:
                return None
            key_fields = [
                field.get("field", "")
                for field in fromstring(
                    node.configuration.get("KeyFields", "<KeyFields/>")
                )
                if field.get("selected") == "True"
            ]
            data_fields = [
                field.get("field", "")
                for field in fromstring(
                    node.configuration.get("DataFields", "<DataFields/>")
                )
                if field.get("selected") == "True"
            ]
            if not key_fields or not data_fields:
                return None
            statements.append(
                f"{name} = {sources[0]}.unpivot("
                f"{json.dumps(key_fields)}, {json.dumps(data_fields)}, "
                '"Name", "Value")'
            )
            references[node.id] = name
        elif operation == "union":
            union_mode = _text(node, "Mode").casefold()
            if len(sources) < 2 or union_mode not in {"byname", "bypos", "byposition"}:
                return None
            if target == "notebook":
                expression = sources[0]
                for source in sources[1:]:
                    if union_mode == "byname":
                        expression += f".unionByName({source}, allowMissingColumns=True)"
                    else:
                        expression += f".union({source})"
                statements.append(f"{name} = {expression}")
            elif union_mode == "byname":
                statements.append(f"    {name} = Table.Combine({{{', '.join(sources)}}})")
            else:
                aligned = [sources[0]]
                for idx, source in enumerate(sources[1:], start=1):
                    src_cols = _unique_step_name(f"{name}_SrcCols{idx}", used_step_names, node.id)
                    tgt_cols = _unique_step_name(f"{name}_TgtCols{idx}", used_step_names, node.id)
                    tmp_cols = _unique_step_name(f"{name}_TmpCols{idx}", used_step_names, node.id)
                    tmp_tbl = _unique_step_name(f"{name}_TmpPos{idx}", used_step_names, node.id)
                    aligned_step = _unique_step_name(
                        f"{name}_Pos{idx}", used_step_names, node.id
                    )
                    statements.extend(
                        [
                            f"    {src_cols} = List.FirstN(Table.ColumnNames({source}), "
                            f"List.Min({{List.Count(Table.ColumnNames({source})), "
                            f"List.Count(Table.ColumnNames({sources[0]}))}}))",
                            f"    {tgt_cols} = List.FirstN(Table.ColumnNames({sources[0]}), "
                            f"List.Count({src_cols}))",
                            f"    {tmp_cols} = List.Transform({{0..List.Count({src_cols}) - 1}}, "
                            'each "__union_tmp_" & Text.From(_))',
                            f"    {tmp_tbl} = Table.RenameColumns({source}, "
                            f"List.Zip({{{src_cols}, {tmp_cols}}}))",
                            f"    {aligned_step} = Table.RenameColumns({tmp_tbl}, "
                            f"List.Zip({{{tmp_cols}, {tgt_cols}}}))",
                        ]
                    )
                    aligned.append(aligned_step)
                statements.append(f"    {name} = Table.Combine({{{', '.join(aligned)}}})")
            references[node.id] = name
        elif operation == "crosstab":
            if len(sources) != 1:
                return None
            group_fields = [
                field.get("field", "")
                for field in fromstring(
                    node.configuration.get("GroupFields", "<GroupFields/>")
                )
            ]
            header_field = _field_text(node, "HeaderField")
            data_field = _field_text(node, "DataField")
            methods = [
                method.get("method", "")
                for method in fromstring(node.configuration.get("Methods", "<Methods/>"))
            ]
            if (
                not group_fields
                or any(not field for field in group_fields)
                or not header_field
                or not data_field
                or methods != ["Sum"]
            ):
                return None
            if target == "notebook":
                statements.append(
                    f"{name} = {sources[0]}.groupBy(*{json.dumps(group_fields)})."
                    f"pivot({json.dumps(header_field)})."
                    f"agg(F.sum(F.col({json.dumps(data_field)}).cast('double')))"
                )
            else:
                selected = [*group_fields, header_field, data_field]
                columns = ", ".join(m_string(field) for field in selected)
                source_step = _unique_step_name(
                    f"{name}_Source", used_step_names, node.id
                )
                statements.extend(
                    [
                        f"    {source_step} = Table.SelectColumns("
                        f"{sources[0]}, {{{columns}}})",
                        f"    {name} = Table.Pivot("
                        f"{source_step}, "
                        f"List.Distinct(Table.Column({source_step}, "
                        f"{m_string(header_field)})), "
                        f"{m_string(header_field)}, {m_string(data_field)}, "
                        "each List.Sum(List.Transform(_, Number.From)))",
                    ]
                )
            references[node.id] = name
        elif operation in {"autofield", "outputdata", "dbfileoutput", "browse"}:
            if len(sources) != 1:
                return None
            references[node.id] = sources[0]
            if len(source_ids) == 1:
                sort_fields[node.id] = sort_fields.get(source_ids[0], [])
        if target == "dataflow":
            node_steps[node.id] = statements[statement_start:]
            node_results[node.id] = references[node.id]
            if node.id not in merged_into:
                references[node.id] = name
    if any(terminal not in references for terminal in terminals):
        return None
    if target == "notebook":
        displays = "\n".join(f"display({references[terminal]})" for terminal in terminals)
        imports = "from pyspark.sql import Window, functions as F"
        code = (
            imports + "\n\n" + "\n".join(statements) + f"\n\n{displays}\n"
        )
        return DagCompilation(code, required_bindings, [], [], [], {})
    loaded_outputs = [
        (variable_names[terminal], references[terminal])
        for terminal in terminals
        if by_id[terminal].name.casefold() in output_operations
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
        anchor_steps[anchor_id].extend(node_steps[node.id])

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
                _m_shared_query(
                    query_name,
                    anchor_steps[node.id],
                    node_results[node.id],
                ),
            ]
        )
        definition_queries.append(query_name)
        group_id = all_assignments.get(query_name)
        for branch_name, branch_steps, branch_result in extra_queries_by_node.get(
            node.id, []
        ):
            kept_queries.add(branch_name)
            if group_id is not None:
                all_assignments[branch_name] = group_id
            query_lines.extend(
                [
                    "",
                    _m_shared_query(branch_name, branch_steps, branch_result),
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


def _unique_step_name(base: str, used: set[str], node_id: str) -> str:
    candidate = base if base not in used else f"{base}_{node_id}"
    while candidate in used:
        candidate = f"{candidate}_s"
    used.add(candidate)
    return candidate


def _m_shared_query(query_name: str, steps: list[str], result: str) -> str:
    if not steps:
        return f"shared {query_name} = {result};"
    formatted = ",\n".join(
        "    " + step.strip().replace("\n", "\n    ")
        for step in steps
    )
    return f"shared {query_name} = let\n{formatted}\nin\n    {result};"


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


def _python_variable(value: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").casefold()
    if not normalized:
        return "stage"
    if normalized[0].isdigit():
        return f"stage_{normalized}"
    return normalized


def _apply_pyspark_renames(expr: str, renames: dict[str, str]) -> str:
    effective = {old: new for old, new in renames.items() if old != new}
    if not effective:
        return expr
    conflict = bool(set(effective.values()) & set(effective))
    if not conflict:
        for old_name, new_name in effective.items():
            expr += f".withColumnRenamed({json.dumps(old_name)}, {json.dumps(new_name)})"
        return expr
    staged: list[tuple[str, str, str]] = [
        (old_name, f"__sel_tmp_{idx}", new_name)
        for idx, (old_name, new_name) in enumerate(effective.items(), start=1)
    ]
    for old_name, tmp_name, _ in staged:
        expr += f".withColumnRenamed({json.dumps(old_name)}, {json.dumps(tmp_name)})"
    for _, tmp_name, new_name in staged:
        expr += f".withColumnRenamed({json.dumps(tmp_name)}, {json.dumps(new_name)})"
    return expr


def _apply_m_renames(
    m_expr: str, renames: dict[str, str], *, ignore_missing: bool
) -> str:
    effective = {old: new for old, new in renames.items() if old != new}
    if not effective:
        return m_expr
    suffix = ", MissingField.Ignore" if ignore_missing else ""
    conflict = bool(set(effective.values()) & set(effective))
    if not conflict:
        pairs = ", ".join(
            "{" + m_string(old_name) + ", " + m_string(new_name) + "}"
            for old_name, new_name in effective.items()
        )
        return f"Table.RenameColumns({m_expr}, {{{pairs}}}{suffix})"
    staged = [
        (old_name, f"__sel_tmp_{idx}", new_name)
        for idx, (old_name, new_name) in enumerate(effective.items(), start=1)
    ]
    phase1 = ", ".join(
        "{" + m_string(old_name) + ", " + m_string(tmp_name) + "}"
        for old_name, tmp_name, _ in staged
    )
    phase2 = ", ".join(
        "{" + m_string(tmp_name) + ", " + m_string(new_name) + "}"
        for _, tmp_name, new_name in staged
    )
    step1 = f"Table.RenameColumns({m_expr}, {{{phase1}}}{suffix})"
    return f"Table.RenameColumns({step1}, {{{phase2}}}{suffix})"


def _join_selection_expression(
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
        pairs = ", ".join(
            "{" + m_string(name) + ", " + m_string(rename) + "}"
            for name, rename in renames.items()
        )
        expression = f"Table.RenameColumns({expression}, {{{pairs}}})"
    return expression


def _text(node: GraphNode, key: str) -> str:
    element = fromstring(node.configuration.get(key, f"<{key}/>"))
    return (element.text or element.get("value", "") or "").strip()


def _field_text(node: GraphNode, key: str) -> str:
    element = fromstring(node.configuration.get(key, f"<{key}/>"))
    return (element.get("field", "") or element.text or "").strip()


def _int_text(node: GraphNode, key: str) -> int | None:
    value = _text(node, key)
    return int(value) if re.fullmatch(r"-?\d+", value) else None


def _text_input(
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


def _filter_expression(node: GraphNode) -> str:
    mode = _text(node, "Mode")
    expression = _text(node, "Expression")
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


def _translate_expression(expression: str, target: Target) -> str | None:
    expression = html.unescape(html.unescape(expression.strip()))
    numeric = re.fullmatch(r"-?\d+(?:\.\d+)?", expression)
    if numeric:
        return (
            f"F.lit({numeric.group(0)})"
            if target == "notebook"
            else numeric.group(0)
        )
    literal = re.fullmatch(r'"([^"\r\n]*)"', expression)
    if literal:
        value = literal.group(1)
        return (
            f"F.lit({json.dumps(value)})"
            if target == "notebook"
            else m_string(value)
        )
    if expression.upper().startswith("IIF(") and expression.endswith(")"):
        arguments = _split_expression_arguments(expression[4:-1])
        if len(arguments) == 3:
            condition = _translate_expression(arguments[0], target)
            true_value = _translate_expression(arguments[1], target)
            false_value = _translate_expression(arguments[2], target)
            if condition and true_value and false_value:
                if target == "notebook":
                    return (
                        f"F.when({condition}, {true_value})."
                        f"otherwise({false_value})"
                    )
                return (
                    f"if {condition} then {true_value} else {false_value}"
                )
    null_or = re.fullmatch(
        r"IsNull\(\[([^\]]+)\]\)\s+OR\s+(.+)",
        expression,
        re.IGNORECASE,
    )
    if null_or:
        field, remainder = null_or.groups()
        translated = _translate_expression(remainder, target)
        if translated is None:
            return None
        if target == "notebook":
            return f"F.col({json.dumps(field)}).isNull() | ({translated})"
        return (
            f"Record.Field(_, {m_string(field)}) = null or ({translated})"
        )
    uppercase = re.fullmatch(r"Uppercase\(\[([^\]]+)\]\)", expression, re.IGNORECASE)
    if uppercase:
        field = uppercase.group(1)
        return (
            f"F.upper(F.col({json.dumps(field)}))"
            if target == "notebook"
            else f"Text.Upper(Text.From(Record.Field(_, {m_string(field)})))"
        )
    concatenation = re.fullmatch(
        r'\[([^\]]+)\]\s*\+\s*"([^"]*)"\s*\+\s*\[([^\]]+)\]'
        r'\s*\+\s*"([^"]*)"\s*\+\s*\[([^\]]+)\]',
        expression,
    )
    if concatenation:
        first, separator_one, second, separator_two, third = concatenation.groups()
        if separator_one != separator_two:
            return None
        if target == "notebook":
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
    converted_arithmetic = re.fullmatch(
        r"ToNumber\(\[([^\]]+)\]\)\s*([+\-*/])\s*"
        r"ToNumber\(\[([^\]]+)\]\)",
        expression,
        re.IGNORECASE,
    )
    if converted_arithmetic:
        left, operator, right = converted_arithmetic.groups()
        if target == "notebook":
            return (
                f"F.col({json.dumps(left)}).cast('double') {operator} "
                f"F.col({json.dumps(right)}).cast('double')"
            )
        return (
            f"Number.From(Record.Field(_, {m_string(left)})) {operator} "
            f"Number.From(Record.Field(_, {m_string(right)}))"
        )
    tax_arithmetic = re.fullmatch(
        r"\[([^\]]+)\]\s*\*\s*\(1\s*\+\s*ToNumber\(\[([^\]]+)\]\)\)",
        expression,
        re.IGNORECASE,
    )
    if tax_arithmetic:
        amount_field, rate_field = tax_arithmetic.groups()
        if target == "notebook":
            return (
                f"F.col({json.dumps(amount_field)}) * "
                f"(F.lit(1) + F.col({json.dumps(rate_field)}).cast('double'))"
            )
        return (
            f"Record.Field(_, {m_string(amount_field)}) * "
            f"(1 + Number.From(Record.Field(_, {m_string(rate_field)})))"
        )
    converted_comparison = re.fullmatch(
        r"ToNumber\(\[([^\]]+)\]\)\s*(>=|<=|!=|=|>|<)\s*"
        r"(-?\d+(?:\.\d+)?)",
        expression,
        re.IGNORECASE,
    )
    if converted_comparison:
        field, operator, value = converted_comparison.groups()
        if target == "notebook":
            operator = "==" if operator == "=" else operator
            return f"F.col({json.dumps(field)}).cast('double') {operator} {value}"
        operator = "<>" if operator == "!=" else operator
        return f"Number.From(Record.Field(_, {m_string(field)})) {operator} {value}"
    conditional = re.fullmatch(
        r'IIF\((\[[^\]\r\n]+\]\s*(?:>=|<=|!=|=|>|<)\s*-?\d+(?:\.\d+)?),\s*'
        r'"([^"\r\n]*)",\s*"([^"\r\n]*)"\)',
        expression,
        re.IGNORECASE,
    )
    if conditional:
        condition, true_value, false_value = conditional.groups()
        translated_condition = _translate_expression(condition, target)
        if translated_condition is None:
            return None
        if target == "notebook":
            return (
                f"F.when({translated_condition}, F.lit({json.dumps(true_value)}))."
                f"otherwise(F.lit({json.dumps(false_value)}))"
            )
        return (
            f"if {translated_condition} then {m_string(true_value)} "
            f"else {m_string(false_value)}"
        )
    field_arithmetic = re.fullmatch(
        r"\[([^\]\r\n]+)\]\s*([+\-*/])\s*\[([^\]\r\n]+)\]",
        expression,
    )
    if field_arithmetic:
        left, operator, right = field_arithmetic.groups()
        if target == "notebook":
            return (
                f"F.col({json.dumps(left)}) {operator} F.col({json.dumps(right)})"
            )
        return (
            f"Record.Field(_, {m_string(left)}) {operator} "
            f"Record.Field(_, {m_string(right)})"
        )
    comparison = re.fullmatch(
        r'\[([^\]\r\n]+)\]\s*(>=|<=|!=|=|>|<)\s*(?:"([^"\r\n]*)"|(-?\d+(?:\.\d+)?))',
        expression,
    )
    if comparison:
        field, operator, text, number = comparison.groups()
        if len(field) > 256:
            return None
        if target == "notebook":
            operator = "==" if operator == "=" else operator
            value = json.dumps(text) if text is not None else number
            return f"F.col({json.dumps(field)}) {operator} {value}"
        operator = "<>" if operator == "!=" else operator
        value = m_string(text) if text is not None else number
        return f"Record.Field(_, {m_string(field)}) {operator} {value}"
    formula = re.fullmatch(
        r"(ToNumber\()?(\[[^\]\r\n]+\])\)?(?:\s*([+\-*/])\s*(-?\d+(?:\.\d+)?))?",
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


def _split_expression_arguments(value: str) -> list[str]:
    arguments: list[str] = []
    start = 0
    depth = 0
    quoted = False
    for index, character in enumerate(value):
        if character == '"':
            quoted = not quoted
        elif not quoted and character == "(":
            depth += 1
        elif not quoted and character == ")":
            depth -= 1
        elif not quoted and character == "," and depth == 0:
            arguments.append(value[start:index].strip())
            start = index + 1
    arguments.append(value[start:].strip())
    return arguments


def _m_value(value: str | None) -> str:
    if value is None:
        return "null"
    return m_string(value)


def _required_configuration(
    node: GraphNode, key: str, diagnostics: list[str]
) -> str | None:
    """Return required tool XML, or record a scaffold diagnostic when it is absent."""
    value = node.configuration.get(key)
    if not value:
        diagnostics.append(f"Tool {node.id}: missing {key}")
        return None
    return value


def _fail_closed_m(candidate: Candidate) -> Candidate:
    """Scaffold dataflow output whose Power Query text is not lexically valid."""
    if (
        candidate.target != "dataflow"
        or candidate.validation_state != "generated_unvalidated"
        or m_text_is_well_formed(candidate.code)
    ):
        return candidate
    message = "Generated Power Query M is not well-formed"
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
