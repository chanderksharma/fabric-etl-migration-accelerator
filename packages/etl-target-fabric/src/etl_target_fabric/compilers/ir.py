"""Bounded Informatica-to-Fabric compiler over canonical ETL IR."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Literal

from etl_migration_core.contracts.ir import (
    EXTENSIBLE_SOURCE_IR_VERSION,
    IR_VERSION,
    AssetType,
    EtlAsset,
    EtlEdge,
    EtlGraph,
    EtlNode,
    EtlPackage,
    GraphKind,
    NodeKind,
    SourcePlatform,
)
from etl_target_fabric.compilers.expr_ast import translate_expression_ast
from etl_target_fabric.compilers.m_literals import m_string, m_text_is_well_formed

CompilationTarget = Literal["dataflow", "notebook", "pipeline"]
ETL_COMPILER_VERSION = "1.5.0"
SUPPORTED_IR_VERSIONS = (IR_VERSION, EXTENSIBLE_SOURCE_IR_VERSION)
SUPPORTED_MAPPING_OPERATIONS = frozenset(
    {
        "source",
        "source_qualifier",
        "xml_source_qualifier",
        "filter",
        "expression",
        "router",
        "aggregator",
        "joiner",
        "custom_transformation",
        "target",
    }
)


@dataclass(frozen=True, slots=True)
class EtlCompiledCandidate:
    """Generated code or explicit scaffold for one canonical asset."""

    asset_id: str
    name: str
    target: CompilationTarget
    validation_state: Literal["generated_unvalidated", "scaffold"]
    deployable: bool
    runtime_ready: bool
    code: str
    diagnostics: tuple[str, ...] = ()
    required_bindings: tuple[str, ...] = ()
    definition_queries: tuple[str, ...] = ()
    loaded_outputs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EtlCompiledTargets:
    """Compiler results reused for routing across every supported target."""

    dataflow: EtlCompiledCandidate
    notebook: EtlCompiledCandidate
    pipeline: EtlCompiledCandidate

    def values(self) -> tuple[EtlCompiledCandidate, ...]:
        return (self.dataflow, self.notebook, self.pipeline)


def compile_asset(
    package: EtlPackage,
    asset: EtlAsset,
    target: CompilationTarget,
) -> EtlCompiledCandidate:
    """Compile one normalized asset to a bounded Fabric target."""
    if package.ir_version not in SUPPORTED_IR_VERSIONS:
        raise ValueError(f"Fabric compiler does not support IR version {package.ir_version!r}")
    if not isinstance(package.source_platform, SourcePlatform):
        raise ValueError(f"Fabric compiler does not support source {package.source_platform!r}")
    if target == "pipeline":
        dataflow = compile_asset(package, asset, "dataflow")
        notebook = (
            compile_asset(package, asset, "notebook")
            if len(asset.mapping_graphs) > 1 and not dataflow.deployable
            else None
        )
        return _compile_pipeline_candidate(asset, dataflow, notebook)
    if not asset.mapping_graphs:
        return _scaffold(
            asset,
            target,
            "Exactly one mapping graph is required for this compiler subset",
        )
    if len(asset.mapping_graphs) > 1:
        return _fail_closed_m(_compile_multi_mapping(asset, target))
    return _fail_closed_m(_compile_mapping(asset, asset.mapping_graphs[0], target))


def compile_asset_targets(
    package: EtlPackage,
    asset: EtlAsset,
) -> EtlCompiledTargets:
    """Compile each target once so routing can reuse dependency analysis."""
    dataflow = compile_asset(package, asset, "dataflow")
    notebook = compile_asset(package, asset, "notebook")
    return EtlCompiledTargets(
        dataflow=dataflow,
        notebook=notebook,
        pipeline=_compile_pipeline_candidate(asset, dataflow, notebook),
    )


def _compile_pipeline_candidate(
    asset: EtlAsset,
    dataflow: EtlCompiledCandidate,
    notebook: EtlCompiledCandidate | None,
) -> EtlCompiledCandidate:
    compute_target: Literal["dataflow", "notebook"] = "dataflow"
    if len(asset.mapping_graphs) == 1 and not dataflow.deployable:
        detail = dataflow.diagnostics[0] if dataflow.diagnostics else "unknown"
        return _scaffold(
            asset,
            "pipeline",
            f"Pipeline dependency is not deployable: {detail}",
        )
    if len(asset.mapping_graphs) > 1 and not dataflow.deployable:
        if notebook is None or not notebook.deployable:
            detail = (
                notebook.diagnostics[0]
                if notebook is not None and notebook.diagnostics
                else "unknown"
            )
            return _scaffold(
                asset,
                "pipeline",
                f"Pipeline dependencies are not deployable: {detail}",
            )
        compute_target = "notebook"
    return _compile_pipeline(asset, compute_target=compute_target)


@dataclass(frozen=True, slots=True)
class _CompiledMappingFragment:
    target: Literal["dataflow", "notebook"]
    lines: list[str]
    definition_queries: list[str]
    source_bindings: list[str]
    transform_bindings: list[str]
    destination_bindings: list[str]
    outputs: list[str]
    uses_sql_transforms: bool


def _compile_multi_mapping(
    asset: EtlAsset,
    target: Literal["dataflow", "notebook"],
) -> EtlCompiledCandidate:
    sessions = _ordered_session_mappings(asset)
    if sessions is None:
        return _scaffold(asset, target, "Orchestration graph contains a cycle")
    if target == "dataflow":
        fragments: list[tuple[str, _CompiledMappingFragment]] = []
        failures: list[str] = []
        for _session_node, session_name, mapping_name, graph in sessions:
            var_prefix = _safe_identifier(session_name)
            result = _compile_mapping_fragment(
                asset,
                graph,
                "dataflow",
                key_prefix=mapping_name,
                var_prefix=var_prefix,
            )
            if isinstance(result, EtlCompiledCandidate):
                detail = result.diagnostics[0] if result.diagnostics else "unsupported"
                failures.append(f"{mapping_name}: {detail}")
            else:
                fragments.append((mapping_name, result))
        if failures:
            return _scaffold(asset, "dataflow", "; ".join(failures[:4]))
        lines = [
            "section Section1;",
            "",
            'shared SourceBindings = error "Configure source bindings before refresh";',
        ]
        definition_queries = ["SourceBindings"]
        if any(fragment.uses_sql_transforms for _, fragment in fragments):
            lines.extend(
                [
                    "",
                    (
                        'shared SqlTransformBindings = error "Configure SQL '
                        'transform functions before refresh";'
                    ),
                ]
            )
            definition_queries.append("SqlTransformBindings")
        source_bindings: list[str] = []
        transform_bindings: list[str] = []
        destination_bindings: list[str] = []
        outputs: list[str] = []
        for _, fragment in fragments:
            lines.extend(fragment.lines)
            definition_queries.extend(fragment.definition_queries)
            source_bindings.extend(fragment.source_bindings)
            transform_bindings.extend(fragment.transform_bindings)
            destination_bindings.extend(fragment.destination_bindings)
            outputs.extend(fragment.outputs)
        return EtlCompiledCandidate(
            asset_id=asset.native_id,
            name=asset.name,
            target="dataflow",
            validation_state="generated_unvalidated",
            deployable=True,
            runtime_ready=False,
            code="\n".join(lines) + "\n",
            required_bindings=tuple(
                dict.fromkeys(
                    [
                        *source_bindings,
                        *transform_bindings,
                        *destination_bindings,
                        "independent semantic parity",
                    ]
                )
            ),
            definition_queries=tuple(definition_queries),
            loaded_outputs=tuple(outputs),
        )

    statements = [
        "from pyspark.sql import functions as F",
        "",
        "source_paths = globals().get('source_paths', {})",
        "transform_bindings = globals().get('transform_bindings', {})",
        "workflow_vars = dict(globals().get('workflow_vars', {}))",
        "",
        "def require_transform(name):",
        "    binding = transform_bindings.get(name)",
        "    if binding is None:",
        '        raise ValueError(f"Configure transform_bindings[{name!r}] before running")',
        "    return binding",
        "",
        "def _read_source(location):",
        '    if location.endswith(".parquet") or "/parquet/" in location.lower():',
        "        return spark.read.parquet(location)",
        '    if "/" not in location and "\\\\" not in location and not location.endswith(".csv"):',
        "        return spark.read.table(location)",
        '    return spark.read.option("header", True).option("inferSchema", True).csv(location)',
    ]
    consolidate_sessions = _consolidates_compute_sessions(asset)
    if not consolidate_sessions:
        statements.append("selected_session = str(globals().get('session', '') or '')")
    if asset.orchestration_graph is not None:
        ordered_tasks = _topological_nodes(asset.orchestration_graph)
        if ordered_tasks is None:
            return _scaffold(asset, "notebook", "Orchestration graph contains a cycle")
        for task in ordered_tasks:
            if task.operation != "assignment":
                continue
            raw_assignments = task.properties.get("assignments")
            if not isinstance(raw_assignments, list):
                continue
            for pair in raw_assignments:
                if isinstance(pair, dict) and pair.get("name"):
                    var_name = str(pair["name"])
                    raw_value = str(pair.get("value", ""))
                    var_value = "" if raw_value == "''" else raw_value
                    param_key = var_name.lstrip("$")
                    if param_key:
                        statements.append(
                            f"{param_key} = globals().get({param_key!r}, {var_value!r})"
                        )
                        statements.append(
                            f"workflow_vars.setdefault({var_name!r}, {param_key})"
                        )
                    else:
                        statements.append(
                            f"workflow_vars.setdefault({var_name!r}, {var_value!r})"
                        )

    source_bindings = []
    transform_bindings = []
    outputs = []
    runners: list[tuple[str, str]] = []
    used_runner_names: set[str] = set()
    for session_node, session_name, mapping_name, graph in sessions:
        var_prefix = _safe_identifier(session_name)
        fragment_result = _compile_mapping_fragment(
            asset,
            graph,
            "notebook",
            key_prefix=mapping_name,
            var_prefix=var_prefix,
        )
        if isinstance(fragment_result, EtlCompiledCandidate):
            return fragment_result
        body_lines: list[str] = []
        if session_node is not None:
            pre_assignments = session_node.properties.get("pre_assignments")
            if isinstance(pre_assignments, list):
                for pair in pre_assignments:
                    if isinstance(pair, dict) and pair.get("name"):
                        body_lines.append(
                            f"workflow_vars[{str(pair['name'])!r}] = "
                            f"workflow_vars.get({str(pair.get('value', ''))!r}, "
                            f"{str(pair.get('value', ''))!r})"
                        )
        body_lines.extend(fragment_result.lines)
        body_lines.extend(f"display({output})" for output in fragment_result.outputs)
        if session_node is not None:
            post_assignments = session_node.properties.get("post_assignments")
            if isinstance(post_assignments, list):
                for pair in post_assignments:
                    if isinstance(pair, dict) and pair.get("name"):
                        body_lines.append(
                            f"workflow_vars[{str(pair['name'])!r}] = "
                            f"workflow_vars.get({str(pair.get('value', ''))!r}, "
                            f"{str(pair.get('value', ''))!r})"
                        )
        if consolidate_sessions:
            statements.extend(["", *body_lines])
        else:
            runner_name = f"_run_{var_prefix}"
            if runner_name in used_runner_names:
                runner_name = f"{runner_name}_{len(used_runner_names) + 1}"
            used_runner_names.add(runner_name)
            runners.append((session_name, runner_name))
            if not body_lines:
                body_lines.append("pass")
            statements.extend(["", f"def {runner_name}():"])
            statements.extend(f"    {line}" if line else "" for line in body_lines)
        source_bindings.extend(fragment_result.source_bindings)
        transform_bindings.extend(fragment_result.transform_bindings)
        outputs.extend(fragment_result.outputs)

    if not consolidate_sessions:
        statements.extend(
            [
                "",
                "for _session_name, _runner in [",
                *[
                    f"    ({session_name!r}, {runner_name}),"
                    for session_name, runner_name in runners
                ],
                "]:",
                "    if not selected_session or selected_session == _session_name:",
                "        _runner()",
            ]
        )
    return EtlCompiledCandidate(
        asset_id=asset.native_id,
        name=asset.name,
        target="notebook",
        validation_state="generated_unvalidated",
        deployable=True,
        runtime_ready=False,
        code="\n".join(statements) + "\n",
        required_bindings=tuple(
            dict.fromkeys(
                [*source_bindings, *transform_bindings, "independent semantic parity"]
            )
        ),
        loaded_outputs=tuple(outputs),
    )


def _compile_mapping(
    asset: EtlAsset,
    graph: EtlGraph,
    target: Literal["dataflow", "notebook"],
) -> EtlCompiledCandidate:
    result = _compile_mapping_fragment(asset, graph, target)
    if isinstance(result, EtlCompiledCandidate):
        return result
    if target == "dataflow":
        lines = [
            "section Section1;",
            "",
            'shared SourceBindings = error "Configure source bindings before refresh";',
        ]
        definition_queries = ["SourceBindings"]
        if result.uses_sql_transforms:
            lines.extend(
                [
                    "",
                    (
                        'shared SqlTransformBindings = error "Configure SQL '
                        'transform functions before refresh";'
                    ),
                ]
            )
            definition_queries.append("SqlTransformBindings")
        lines.extend(result.lines)
        definition_queries.extend(result.definition_queries)
        return EtlCompiledCandidate(
            asset_id=asset.native_id,
            name=asset.name,
            target=target,
            validation_state="generated_unvalidated",
            deployable=True,
            runtime_ready=False,
            code="\n".join(lines) + "\n",
            required_bindings=(
                *result.source_bindings,
                *result.transform_bindings,
                *result.destination_bindings,
                "independent semantic parity",
            ),
            definition_queries=tuple(definition_queries),
            loaded_outputs=tuple(result.outputs),
        )

    statements = [
        "from pyspark.sql import functions as F",
        "",
        "source_paths = globals().get('source_paths', {})",
        "transform_bindings = globals().get('transform_bindings', {})",
        "",
        "def require_transform(name):",
        "    binding = transform_bindings.get(name)",
        "    if binding is None:",
        '        raise ValueError(f"Configure transform_bindings[{name!r}] before running")',
        "    return binding",
        "",
        "def _read_source(location):",
        '    if location.endswith(".parquet") or "/parquet/" in location.lower():',
        "        return spark.read.parquet(location)",
        '    if "/" not in location and "\\\\" not in location and not location.endswith(".csv"):',
        "        return spark.read.table(location)",
        '    return spark.read.option("header", True).option("inferSchema", True).csv(location)',
        *result.lines,
        "",
        *[f"display({output})" for output in result.outputs],
    ]
    return EtlCompiledCandidate(
        asset_id=asset.native_id,
        name=asset.name,
        target=target,
        validation_state="generated_unvalidated",
        deployable=True,
        runtime_ready=False,
        code="\n".join(statements) + "\n",
        required_bindings=(
            *result.source_bindings,
            *result.transform_bindings,
            "independent semantic parity",
        ),
        loaded_outputs=tuple(result.outputs),
    )


def _compile_mapping_fragment(
    asset: EtlAsset,
    graph: EtlGraph,
    target: Literal["dataflow", "notebook"],
    *,
    key_prefix: str | None = None,
    var_prefix: str | None = None,
) -> _CompiledMappingFragment | EtlCompiledCandidate:
    if graph.kind is not GraphKind.MAPPING:
        return _scaffold(asset, target, "A mapping graph is required")
    ordered = _topological_nodes(graph)
    if ordered is None:
        return _scaffold(asset, target, "Mapping graph contains a cycle")
    unsupported = sorted(
        {
            node.operation
            for node in ordered
            if node.operation not in SUPPORTED_MAPPING_OPERATIONS
        }
    )
    if target == "dataflow" and unsupported:
        return _scaffold(
            asset,
            target,
            f"Unsupported operations: {', '.join(unsupported)}",
        )

    incoming: dict[str, list[EtlEdge]] = {node.native_id: [] for node in ordered}
    for edge in graph.edges:
        incoming[edge.target].append(edge)
    by_id = {node.native_id: node for node in ordered}
    names = _query_names(ordered, prefix=var_prefix)
    if target == "dataflow":
        return _compile_dataflow_mapping(
            asset,
            ordered,
            incoming,
            by_id,
            names,
            key_prefix=key_prefix,
        )

    route_names: dict[tuple[str, str], str] = {}
    used_py_names: set[str] = set(names.values())
    source_bindings: list[str] = []
    transform_bindings: list[str] = []
    outputs: list[str] = []
    statements: list[str] = []
    for node in ordered:
        name = names[node.native_id]
        binding_key = (
            f"{key_prefix}/{node.native_id}" if key_prefix else node.native_id
        )
        sources = _incoming_query_names(
            node.native_id,
            incoming,
            by_id,
            names,
            route_names,
        )
        if sources is None:
            return _scaffold(
                asset,
                target,
                f"Unsupported {node.operation} output routing",
            )
        if node.operation == "router":
            notebook_routes = _notebook_router_statements(
                node,
                name,
                sources,
                incoming_edges=incoming[node.native_id],
                by_id=by_id,
                used_names_global=used_py_names,
                binding_key=binding_key,
            )
            if notebook_routes is None:
                return _scaffold(
                    asset,
                    target,
                    "Unsupported router configuration",
                )
            route_statements, route_outputs, uses_binding = notebook_routes
            statements.extend(route_statements)
            for group, query_name in route_outputs:
                route_names[(node.native_id, group)] = query_name
                used_py_names.add(query_name)
            if uses_binding:
                transform_bindings.append(
                    f"transform_bindings[{binding_key!r}] (router)"
                )
            continue
        generated_statements = _notebook_statements(
            node,
            name,
            sources,
            incoming_edges=incoming[node.native_id],
            by_id=by_id,
            source_names=names,
            route_names=route_names,
            used_py_names=used_py_names,
            binding_key=binding_key,
        )
        if generated_statements is None:
            arguments = ", ".join(sources)
            generated_statements = [
                f"{name} = require_transform({json.dumps(binding_key)})({arguments})"
            ]
            transform_bindings.append(
                f"transform_bindings[{binding_key!r}] ({node.operation})"
            )
        statements.extend(generated_statements)
        if node.kind is NodeKind.SOURCE:
            source_bindings.append(f"source_paths[{binding_key!r}]")
        if node.kind is NodeKind.TARGET:
            outputs.append(name)
    return _CompiledMappingFragment(
        target=target,
        lines=statements,
        definition_queries=[],
        source_bindings=source_bindings,
        transform_bindings=transform_bindings,
        destination_bindings=[],
        outputs=outputs,
        uses_sql_transforms=False,
    )


def _consolidates_compute_sessions(asset: EtlAsset) -> bool:
    if len(asset.mapping_graphs) <= 1 or asset.orchestration_graph is None:
        return True
    ordered = _topological_nodes(asset.orchestration_graph)
    if ordered is None:
        return False
    task_nodes = [
        node
        for node in ordered
        if node.kind not in {NodeKind.CONTROL, NodeKind.ANNOTATION}
    ]
    session_operations = {"mapping_task", "mappingtask", "session"}
    session_indices = [
        index
        for index, node in enumerate(task_nodes)
        if node.operation in session_operations
    ]
    return (
        len(session_indices) > 1
        and session_indices == list(range(session_indices[0], session_indices[-1] + 1))
        and session_indices[-1] == len(task_nodes) - 1
    )


def _compile_pipeline(
    asset: EtlAsset,
    *,
    compute_target: Literal["dataflow", "notebook"] = "dataflow",
) -> EtlCompiledCandidate:
    graph = asset.orchestration_graph
    if graph is None or graph.kind is not GraphKind.ORCHESTRATION:
        return _scaffold(asset, "pipeline", "An orchestration graph is required")
    ordered = _topological_nodes(graph)
    if ordered is None:
        return _scaffold(asset, "pipeline", "Orchestration graph contains a cycle")
    task_nodes = [
        node
        for node in ordered
        if node.kind not in {NodeKind.CONTROL, NodeKind.ANNOTATION}
    ]
    if (
        asset.asset_type is AssetType.WORKFLOW
        and len(asset.mapping_graphs) == 1
        and len(task_nodes) == 1
        and task_nodes[0].operation == "session"
    ):
        return _scaffold(
            asset,
            "pipeline",
            "A single PowerCenter session deploys directly as Dataflow Gen2; "
            "a Fabric Pipeline is not required",
        )
    if not task_nodes:
        return _scaffold(
            asset,
            "pipeline",
            "At least one mapping task or session is required for this compiler subset",
        )
    supported = {"mapping_task", "mappingtask", "session", "assignment"}
    unsupported = sorted(
        {node.operation for node in task_nodes if node.operation not in supported}
    )
    if unsupported:
        return _scaffold(
            asset,
            "pipeline",
            f"Unsupported orchestration operations: {', '.join(unsupported)}",
        )

    predecessors: dict[str, list[str]] = {node.native_id: [] for node in ordered}
    for edge in graph.edges:
        predecessors[edge.target].append(edge.source)
    terminal_activities: dict[str, list[str]] = {}
    for node in ordered:
        if node.kind in {NodeKind.CONTROL, NodeKind.ANNOTATION}:
            inherited: list[str] = []
            for pred in predecessors[node.native_id]:
                inherited.extend(terminal_activities.get(pred, []))
            terminal_activities[node.native_id] = list(dict.fromkeys(inherited))
            continue
        terminal_activities[node.native_id] = [node.name]

    activities: list[dict[str, object]] = []
    pipeline_variables: dict[str, dict[str, str]] = {}
    session_nodes: list[EtlNode] = []
    used_activity_names: set[str] = set()
    session_operations = {"mapping_task", "mappingtask", "session"}
    session_indices = [
        index
        for index, node in enumerate(task_nodes)
        if node.operation in session_operations
    ]
    consolidate_compute = (
        len(asset.mapping_graphs) > 1 and _consolidates_compute_sessions(asset)
    )
    for node in task_nodes:
        dep_activity_names: list[str] = []
        for pred in predecessors[node.native_id]:
            dep_activity_names.extend(terminal_activities.get(pred, []))
        dependencies = [
            {"activity": activity_name, "dependencyConditions": ["Succeeded"]}
            for activity_name in dict.fromkeys(dep_activity_names)
        ]
        if node.operation == "assignment":
            raw_assignments = node.properties.get("assignments")
            pairs = (
                [
                    pair
                    for pair in raw_assignments
                    if isinstance(pair, dict) and pair.get("name")
                ]
                if isinstance(raw_assignments, list)
                else []
            )
            if not pairs:
                pairs = [{"name": "workflow_initialized", "value": "true"}]
            created_names: list[str] = []
            for index, pair in enumerate(pairs, start=1):
                raw_name = str(pair["name"])
                var_name = raw_name.lstrip("$") or f"var_{index}"
                raw_val = str(pair.get("value", ""))
                clean_val = "" if raw_val == "''" else raw_val
                pipeline_variables[var_name] = {"type": "String", "defaultValue": ""}
                activity_name = (
                    node.name
                    if len(pairs) == 1 and node.name not in used_activity_names
                    else f"{node.name}_{_safe_identifier(var_name)}"
                )
                if activity_name in used_activity_names:
                    activity_name = f"{activity_name}_{index}"
                used_activity_names.add(activity_name)
                created_names.append(activity_name)
                activities.append(
                    {
                        "name": activity_name,
                        "type": "SetVariable",
                        "dependsOn": dependencies,
                        "typeProperties": {
                            "variableName": var_name,
                            "value": clean_val,
                        },
                    }
                )
            terminal_activities[node.native_id] = created_names
            continue

        session_nodes.append(node)
        if consolidate_compute:
            if node.native_id != task_nodes[session_indices[0]].native_id:
                continue
            activity_name = f"Run_{asset.name}"
            if activity_name in used_activity_names:
                activity_name = f"{activity_name}_{len(used_activity_names) + 1}"
            used_activity_names.add(activity_name)
            terminal_activities[node.native_id] = [activity_name]
            if compute_target == "notebook":
                notebook_params: dict[str, dict[str, str]] = {
                    var_name: {
                        "value": f"@variables('{var_name}')",
                        "type": "string",
                    }
                    for var_name in pipeline_variables
                }
                activities.append(
                    {
                        "name": activity_name,
                        "type": "TridentNotebook",
                        "dependsOn": dependencies,
                        "policy": {
                            "timeout": "0.12:00:00",
                            "retry": 0,
                            "retryIntervalInSeconds": 30,
                            "secureInput": False,
                            "secureOutput": False,
                        },
                        "typeProperties": {
                            "notebookId": "{{NOTEBOOK_ITEM_ID}}",
                            "parameters": notebook_params,
                            "workspaceId": "{{WORKSPACE_ID}}",
                        },
                    }
                )
            else:
                activities.append(
                    {
                        "name": activity_name,
                        "type": "RefreshDataflow",
                        "dependsOn": dependencies,
                        "policy": {
                            "timeout": "0.12:00:00",
                            "retry": 0,
                            "retryIntervalInSeconds": 30,
                            "secureInput": False,
                            "secureOutput": False,
                        },
                        "typeProperties": {
                            "dataflowId": "{{DATAFLOW_ITEM_ID}}",
                            "workspaceId": "{{WORKSPACE_ID}}",
                        },
                    }
                )
            continue

        activity_name = node.name
        if activity_name in used_activity_names:
            activity_name = f"{activity_name}_{len(used_activity_names) + 1}"
        used_activity_names.add(activity_name)
        terminal_activities[node.native_id] = [activity_name]
        if compute_target == "notebook":
            parameters: dict[str, dict[str, str]] = (
                {"session": {"value": node.name, "type": "string"}}
                if len(asset.mapping_graphs) > 1
                else {}
            )
            activities.append(
                {
                    "name": activity_name,
                    "type": "TridentNotebook",
                    "dependsOn": dependencies,
                    "policy": {
                        "timeout": "0.12:00:00",
                        "retry": 0,
                        "retryIntervalInSeconds": 30,
                        "secureInput": False,
                        "secureOutput": False,
                    },
                    "typeProperties": {
                        "notebookId": "{{NOTEBOOK_ITEM_ID}}",
                        "parameters": parameters,
                        "workspaceId": "{{WORKSPACE_ID}}",
                    },
                }
            )
        else:
            activities.append(
                {
                    "name": activity_name,
                    "type": "RefreshDataflow",
                    "dependsOn": dependencies,
                    "policy": {
                        "timeout": "0.12:00:00",
                        "retry": 0,
                        "retryIntervalInSeconds": 30,
                        "secureInput": False,
                        "secureOutput": False,
                    },
                    "typeProperties": {
                        "dataflowId": "{{DATAFLOW_ITEM_ID}}",
                        "workspaceId": "{{WORKSPACE_ID}}",
                    },
                }
            )

    properties_body: dict[str, object] = {"activities": activities}
    if pipeline_variables:
        properties_body["variables"] = pipeline_variables
    content = {"properties": properties_body}
    binding_prefix = "notebook_items" if compute_target == "notebook" else "dataflow_items"
    return EtlCompiledCandidate(
        asset_id=asset.native_id,
        name=asset.name,
        target="pipeline",
        validation_state="generated_unvalidated",
        deployable=True,
        runtime_ready=False,
        code=json.dumps(content, indent=2, sort_keys=True),
        required_bindings=(
            "workspace_id",
            *tuple(f"{binding_prefix}[{node.native_id!r}]" for node in session_nodes),
            "independent semantic parity",
        ),
    )


def _ordered_session_mappings(
    asset: EtlAsset,
) -> list[tuple[EtlNode | None, str, str, EtlGraph]] | None:
    graphs_with_names = [
        (_graph_mapping_name(graph, index), graph)
        for index, graph in enumerate(asset.mapping_graphs)
    ]
    if asset.orchestration_graph is None:
        return [
            (None, f"stage_{index + 1}", name, graph)
            for index, (name, graph) in enumerate(graphs_with_names)
        ]
    ordered = _topological_nodes(asset.orchestration_graph)
    if ordered is None:
        return None
    session_nodes = [
        node
        for node in ordered
        if node.operation in {"session", "mapping_task", "mappingtask"}
    ]
    by_name: dict[str, list[int]] = {}
    for index, (name, _graph) in enumerate(graphs_with_names):
        by_name.setdefault(name, []).append(index)
    used_indices: set[int] = set()
    result: list[tuple[EtlNode | None, str, str, EtlGraph]] = []
    for session_index, node in enumerate(session_nodes):
        mapped = node.properties.get("mapping_name")
        matched_index: int | None = None
        if isinstance(mapped, str) and mapped in by_name:
            for candidate_index in by_name[mapped]:
                if candidate_index not in used_indices:
                    matched_index = candidate_index
                    break
        if (
            matched_index is None
            and len(session_nodes) == len(graphs_with_names)
            and session_index not in used_indices
        ):
            matched_index = session_index
        if matched_index is None:
            for candidate_index in range(len(graphs_with_names)):
                if candidate_index not in used_indices:
                    matched_index = candidate_index
                    break
        if matched_index is None:
            continue
        used_indices.add(matched_index)
        mapping_name, graph = graphs_with_names[matched_index]
        result.append((node, node.name, mapping_name, graph))
    for index, (mapping_name, graph) in enumerate(graphs_with_names):
        if index not in used_indices:
            result.append((None, mapping_name, mapping_name, graph))
    return result


def _graph_mapping_name(graph: EtlGraph, index: int) -> str:
    for node in graph.nodes:
        if node.source_location and node.source_location.object_path:
            parts = node.source_location.object_path.split("/")
            if len(parts) >= 2 and parts[0] == "MAPPING" and parts[1]:
                return parts[1]
    return f"mapping_{index + 1}"


def _safe_identifier(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_").casefold()
    if not cleaned:
        return "stage"
    if cleaned[0].isdigit():
        return f"stage_{cleaned}"
    return cleaned


def _incoming_query_names(
    node_id: str,
    incoming: dict[str, list[EtlEdge]],
    by_id: dict[str, EtlNode],
    names: dict[str, str],
    route_names: dict[tuple[str, str], str],
) -> list[str] | None:
    sources: list[str] = []
    for edge in incoming[node_id]:
        source = by_id[edge.source]
        if source.operation == "router":
            groups = _string_map(source.properties.get("port_groups"))
            group = groups.get(edge.source_port or "")
            if group is None:
                return None
            query_name = route_names.get((source.native_id, group))
            if query_name is None:
                return None
        else:
            query_name = names[source.native_id]
        if query_name not in sources:
            sources.append(query_name)
    return sources


def _compile_dataflow_mapping(
    asset: EtlAsset,
    ordered: list[EtlNode],
    incoming: dict[str, list[EtlEdge]],
    by_id: dict[str, EtlNode],
    names: dict[str, str],
    *,
    key_prefix: str | None = None,
) -> _CompiledMappingFragment | EtlCompiledCandidate:
    stream_order: list[str] = []
    stream_node: dict[str, EtlNode] = {}
    stream_query_name: dict[str, str] = {}
    stream_incoming: dict[str, list[str]] = {}
    stream_outgoing: dict[str, list[str]] = {}
    route_stream_ids: dict[tuple[str, str], str] = {}
    router_plans: dict[str, tuple[str, list[tuple[str, str]], str]] = {}

    for node in ordered:
        name = names[node.native_id]
        upstream: list[str] = []
        for edge in incoming[node.native_id]:
            source = by_id[edge.source]
            if source.operation == "router":
                groups = _string_map(source.properties.get("port_groups"))
                group = groups.get(edge.source_port or "")
                if group is None:
                    return _scaffold(
                        asset, "dataflow", f"Unsupported {node.operation} output routing"
                    )
                up_id = route_stream_ids.get((source.native_id, group))
                if up_id is None:
                    return _scaffold(
                        asset, "dataflow", f"Unsupported {node.operation} output routing"
                    )
            else:
                up_id = source.native_id
            if up_id not in upstream:
                upstream.append(up_id)

        if node.operation == "router":
            if len(upstream) != 1:
                return _scaffold(asset, "dataflow", "Unsupported router configuration")
            plans = _dataflow_router_plans(node, name)
            if plans is None:
                return _scaffold(asset, "dataflow", "Unsupported router configuration")
            for group_name, route_name, aliases, condition in plans:
                sid = f"{node.native_id}::{group_name}"
                route_stream_ids[(node.native_id, group_name)] = sid
                router_plans[sid] = (route_name, aliases, condition)
                stream_order.append(sid)
                stream_node[sid] = node
                stream_query_name[sid] = route_name
                stream_incoming[sid] = list(upstream)
                stream_outgoing[sid] = []
                stream_outgoing[upstream[0]].append(sid)
            continue

        sid = node.native_id
        stream_order.append(sid)
        stream_node[sid] = node
        stream_query_name[sid] = name
        stream_incoming[sid] = upstream
        stream_outgoing[sid] = []
        for up_id in upstream:
            stream_outgoing[up_id].append(sid)

    merged_into: dict[str, str] = {}
    for sid in stream_order:
        if len(stream_outgoing[sid]) != 1 or stream_node[sid].kind is NodeKind.TARGET:
            continue
        successor = stream_outgoing[sid][0]
        if len(stream_incoming[successor]) != 1:
            continue
        merged_into[sid] = successor

    used_step_names = set(stream_query_name.values())
    stream_refs: dict[str, str] = {}
    stream_steps: dict[str, list[str]] = {}
    stream_results: dict[str, str] = {}
    source_bindings: list[str] = []
    transform_bindings: list[str] = []
    destination_bindings: list[str] = []
    outputs: list[str] = []
    uses_sql_transforms = any(_sql_query(node) for node in ordered)

    for sid in stream_order:
        node = stream_node[sid]
        query_name = stream_query_name[sid]
        sources = [stream_refs[up] for up in stream_incoming[sid]]
        if sid in router_plans:
            route_name, aliases, condition = router_plans[sid]
            steps, result_ident = _dataflow_router_branch_steps(
                route_name,
                sources[0],
                aliases,
                condition,
                used_step_names,
                incoming_edges=incoming[node.native_id],
                by_id=by_id,
            )
        else:
            binding_key = (
                f"{key_prefix}/{node.native_id}" if key_prefix else node.native_id
            )
            node_steps_result = _dataflow_node_steps(
                node,
                query_name,
                sources,
                used_step_names,
                incoming_edges=incoming[node.native_id],
                by_id=by_id,
                stream_refs=stream_refs,
                route_stream_ids=route_stream_ids,
                binding_key=binding_key,
            )
            if node_steps_result is None:
                return _scaffold(
                    asset, "dataflow", f"Unsupported {node.operation} configuration"
                )
            steps, result_ident = node_steps_result
            if node.kind is NodeKind.SOURCE:
                source_bindings.append(f"source_queries[{binding_key!r}]")
            if node.operation == "custom_transformation":
                transform_bindings.append(f"sql_transforms[{binding_key!r}]")
            if node.kind is NodeKind.TARGET:
                outputs.append(query_name)
                destination_bindings.append(f"destinations[{query_name!r}]")
        stream_steps[sid] = steps
        stream_results[sid] = result_ident
        stream_refs[sid] = result_ident if sid in merged_into else query_name

    anchor_steps: dict[str, list[str]] = {
        sid: [] for sid in stream_order if sid not in merged_into
    }
    for sid in stream_order:
        anchor = sid
        while anchor in merged_into:
            anchor = merged_into[anchor]
        anchor_steps[anchor].extend(stream_steps[sid])

    lines: list[str] = []
    definition_queries: list[str] = []
    for sid in stream_order:
        if sid in merged_into:
            continue
        query_name = stream_query_name[sid]
        definition_queries.append(query_name)
        lines.extend(
            [
                "",
                _format_m_query(
                    query_name,
                    anchor_steps[sid],
                    stream_results[sid],
                ),
            ]
        )

    return _CompiledMappingFragment(
        target="dataflow",
        lines=lines,
        definition_queries=definition_queries,
        source_bindings=source_bindings,
        transform_bindings=transform_bindings,
        destination_bindings=destination_bindings,
        outputs=outputs,
        uses_sql_transforms=uses_sql_transforms,
    )


def _unique_m_step(base: str, used: set[str]) -> str:
    candidate = base
    suffix = 1
    while candidate in used:
        suffix += 1
        candidate = f"{base}_{suffix}"
    used.add(candidate)
    return candidate


def _format_m_query(query_name: str, steps: list[str], result: str) -> str:
    if not steps:
        return f"shared {query_name} = {result};"
    formatted = ",\n".join("    " + step for step in steps)
    return f"shared {query_name} = let\n{formatted}\nin\n    {result};"


def _dataflow_router_plans(
    node: EtlNode,
    base_name: str,
) -> list[tuple[str, str, list[tuple[str, str]], str]] | None:
    raw_groups = node.properties.get("router_groups")
    if not isinstance(raw_groups, list):
        return None
    groups = [
        {
            "name": str(group.get("name", "")),
            "type": str(group.get("type", "")),
            "expression": str(group.get("expression", "")),
        }
        for group in raw_groups
        if isinstance(group, dict)
        and str(group.get("type", "")).startswith("OUTPUT")
        and str(group.get("name", ""))
    ]
    if not groups:
        return None
    translated_conditions: list[str] = []
    for group in groups:
        if group["type"] == "OUTPUT/DEFAULT":
            continue
        translated = _translate_powercenter_condition(
            group["expression"],
            "dataflow",
        )
        if translated is None:
            return None
        translated_conditions.append(translated)
    port_groups = _string_map(node.properties.get("port_groups"))
    ref_fields = _string_map(node.properties.get("port_ref_fields"))
    routes: list[tuple[str, str, list[tuple[str, str]], str]] = []
    used_names: set[str] = set()
    for group in groups:
        condition = (
            "not (" + " or ".join(f"({value})" for value in translated_conditions) + ")"
            if group["type"] == "OUTPUT/DEFAULT"
            else _translate_powercenter_condition(group["expression"], "dataflow")
        )
        if not condition:
            return None
        aliases = [
            (port.name, ref_fields[port.name])
            for port in node.ports
            if port.direction == "output"
            and port_groups.get(port.name) == group["name"]
            and port.name in ref_fields
        ]
        suffix = re.sub(r"[^A-Za-z0-9_]+", "_", group["name"]).strip("_").casefold()
        query_name = f"{base_name}_{suffix or 'route'}"
        if query_name in used_names:
            query_name = f"{query_name}_{len(used_names) + 1}"
        used_names.add(query_name)
        routes.append((group["name"], query_name, aliases, condition))
    return routes


def _dataflow_router_branch_steps(
    route_name: str,
    source: str,
    aliases: list[tuple[str, str]],
    condition: str,
    used_step_names: set[str],
    *,
    incoming_edges: list[EtlEdge] | None = None,
    by_id: dict[str, EtlNode] | None = None,
) -> tuple[list[str], str]:
    rename_steps, current = _apply_m_port_renames(
        source, route_name, incoming_edges or [], by_id or {}, used_step_names
    )
    if not aliases:
        return [
            *rename_steps,
            f"{route_name} = Table.SelectRows({current}, each {condition})",
        ], route_name
    steps: list[str] = list(rename_steps)
    previous = current
    for index, (alias_name, ref_field) in enumerate(aliases, start=1):
        step = _unique_m_step(f"{route_name}_alias{index}", used_step_names)
        steps.append(
            f"{step} = Table.AddColumn("
            f"{previous}, {m_string(alias_name)}, each Record.Field(_, {m_string(ref_field)}))"
        )
        previous = step
    steps.append(f"{route_name} = Table.SelectRows({previous}, each {condition})")
    return steps, route_name


def _port_rename_plan(
    edges: list[EtlEdge],
    by_id: dict[str, EtlNode],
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
            ref_fields = _string_map(upstream.properties.get("port_ref_fields"))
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


def _apply_m_port_renames(
    source_ident: str,
    step_prefix: str,
    edges: list[EtlEdge],
    by_id: dict[str, EtlNode],
    used_step_names: set[str],
) -> tuple[list[str], str]:
    renames, copies, needs_staging = _port_rename_plan(edges, by_id)
    if not renames and not copies:
        return [], source_ident
    steps: list[str] = []
    current = source_ident
    if not needs_staging:
        for index, (src_port, dst_port) in enumerate(copies, start=1):
            step = _unique_m_step(f"{step_prefix}_copy{index}", used_step_names)
            steps.append(
                f"{step} = Table.AddColumn({current}, {m_string(dst_port)}, "
                f"each Record.Field(_, {m_string(src_port)}))"
            )
            current = step
        if renames:
            step = _unique_m_step(f"{step_prefix}_renamed", used_step_names)
            pairs = ", ".join(
                "{" + m_string(src_port) + ", " + m_string(dst_port) + "}"
                for src_port, dst_port in renames
            )
            steps.append(
                f"{step} = Table.RenameColumns({current}, {{{pairs}}}, MissingField.Ignore)"
            )
            current = step
        return steps, current
    # Stage chains/swaps (e.g. A->B, B->C or A->B, B->A) through temporary names.
    staged_copies: list[tuple[str, str]] = []
    for index, (src_port, dst_port) in enumerate(copies, start=1):
        tmp_col = f"__port_copy_{index}"
        step = _unique_m_step(f"{step_prefix}_stage_copy{index}", used_step_names)
        steps.append(
            f"{step} = Table.AddColumn({current}, {m_string(tmp_col)}, "
            f"each Record.Field(_, {m_string(src_port)}))"
        )
        current = step
        staged_copies.append((tmp_col, dst_port))
    staged_renames: list[tuple[str, str]] = []
    if renames:
        phase1_pairs: list[str] = []
        for index, (src_port, dst_port) in enumerate(renames, start=1):
            tmp_col = f"__port_ren_{index}"
            phase1_pairs.append("{" + m_string(src_port) + ", " + m_string(tmp_col) + "}")
            staged_renames.append((tmp_col, dst_port))
        step = _unique_m_step(f"{step_prefix}_stage_ren", used_step_names)
        steps.append(
            f"{step} = Table.RenameColumns({current}, {{{', '.join(phase1_pairs)}}}, "
            "MissingField.Ignore)"
        )
        current = step
    final_pairs = [
        "{" + m_string(tmp_col) + ", " + m_string(dst_port) + "}"
        for tmp_col, dst_port in (*staged_renames, *staged_copies)
    ]
    step = _unique_m_step(f"{step_prefix}_renamed", used_step_names)
    steps.append(
        f"{step} = Table.RenameColumns({current}, {{{', '.join(final_pairs)}}}, "
        "MissingField.Ignore)"
    )
    return steps, step


def _apply_pyspark_port_renames(
    source_expr: str,
    edges: list[EtlEdge],
    by_id: dict[str, EtlNode],
) -> str:
    renames, copies, needs_staging = _port_rename_plan(edges, by_id)
    if not renames and not copies:
        return source_expr
    expr = source_expr
    if not needs_staging:
        for src_port, dst_port in copies:
            expr += f".withColumn({json.dumps(dst_port)}, F.col({json.dumps(src_port)}))"
        for src_port, dst_port in renames:
            expr += f".withColumnRenamed({json.dumps(src_port)}, {json.dumps(dst_port)})"
        return expr
    staged_copies: list[tuple[str, str]] = []
    for index, (src_port, dst_port) in enumerate(copies, start=1):
        tmp_col = f"__port_copy_{index}"
        expr += f".withColumn({json.dumps(tmp_col)}, F.col({json.dumps(src_port)}))"
        staged_copies.append((tmp_col, dst_port))
    staged_renames: list[tuple[str, str]] = []
    for index, (src_port, dst_port) in enumerate(renames, start=1):
        tmp_col = f"__port_ren_{index}"
        expr += f".withColumnRenamed({json.dumps(src_port)}, {json.dumps(tmp_col)})"
        staged_renames.append((tmp_col, dst_port))
    for tmp_col, dst_port in (*staged_renames, *staged_copies):
        expr += f".withColumnRenamed({json.dumps(tmp_col)}, {json.dumps(dst_port)})"
    return expr


def _parse_joiner_condition(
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


def _resolve_joiner_spec(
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
    key_pairs = _parse_joiner_condition(raw_condition)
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


def _translate_powercenter_agg(
    expression: str,
    target: Literal["dataflow", "notebook"],
) -> str | None:
    """Translate a bounded PowerCenter Aggregator output expression."""
    value = expression.strip()
    if not value:
        return None
    agg_match = re.fullmatch(
        r"(?i)(SUM|COUNT|MAX|MIN|AVG)\(\s*(\*|[A-Za-z_][A-Za-z0-9_]*)\s*\)"
        r"(?:\s*([+\-])\s*(\d+(?:\.\d+)?))?",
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
    if re.fullmatch(r"-?\d+(?:\.\d+)?", value):
        return f"F.lit({value})" if target == "notebook" else value
    str_match = re.fullmatch(r"'([^']*)'|\"([^\"]*)\"", value)
    if str_match:
        raw = str_match.group(1) if str_match.group(1) is not None else str_match.group(2)
        return f"F.lit({json.dumps(raw)})" if target == "notebook" else m_string(raw)
    return None


def _local_variable_names(node: EtlNode) -> list[str]:
    raw = node.properties.get("local_variable_ports")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if isinstance(item, str) and item]


def _dataflow_node_steps(
    node: EtlNode,
    name: str,
    sources: list[str],
    used_step_names: set[str],
    *,
    incoming_edges: list[EtlEdge] | None = None,
    by_id: dict[str, EtlNode] | None = None,
    stream_refs: dict[str, str] | None = None,
    route_stream_ids: dict[tuple[str, str], str] | None = None,
    binding_key: str | None = None,
) -> tuple[list[str], str] | None:
    key = binding_key or node.native_id
    node_map = by_id or {}
    edges_in = incoming_edges or []
    if node.operation == "source":
        return [f"{name} = Record.Field(SourceBindings, {m_string(key)})"], name
    if node.operation == "joiner":
        source_for_edge: dict[int, str] = {}
        if stream_refs is not None:
            for index, edge in enumerate(edges_in):
                up = node_map.get(edge.source)
                if up is not None and up.operation == "router" and route_stream_ids is not None:
                    groups = _string_map(up.properties.get("port_groups"))
                    grp = groups.get(edge.source_port or "")
                    sid = route_stream_ids.get((up.native_id, grp or ""))
                    if sid and sid in stream_refs:
                        source_for_edge[index] = stream_refs[sid]
                elif edge.source in stream_refs:
                    source_for_edge[index] = stream_refs[edge.source]
        spec = _resolve_joiner_spec(node, sources, edges_in, source_for_edge)
        if spec is None:
            return None
        left_src, right_src, left_keys, right_keys, _py_how, m_kind, left_edges, right_edges = spec
        steps: list[str] = []
        left_steps, left_ident = _apply_m_port_renames(
            left_src, f"{name}_left", left_edges, node_map, used_step_names
        )
        steps.extend(left_steps)
        right_steps, right_ident = _apply_m_port_renames(
            right_src, f"{name}_right", right_edges, node_map, used_step_names
        )
        steps.extend(right_steps)
        left_keys_m = ", ".join(m_string(k) for k in left_keys)
        right_keys_m = ", ".join(m_string(k) for k in right_keys)
        colliding_keys = [
            rk for lk, rk in zip(left_keys, right_keys, strict=True) if lk == rk
        ]
        joined = _unique_m_step(f"{name}_joined", used_step_names)
        right_cols = _unique_m_step(f"{name}_right_cols", used_step_names)
        out_cols = _unique_m_step(f"{name}_out_cols", used_step_names)
        if m_kind == "JoinKind.FullOuter" and colliding_keys:
            colliding_m = ", ".join(m_string(k) for k in colliding_keys)
            expanded = _unique_m_step(f"{name}_expanded", used_step_names)
            steps.extend(
                [
                    f"{joined} = Table.NestedJoin({left_ident}, {{{left_keys_m}}}, "
                    f"{right_ident}, {{{right_keys_m}}}, {m_string('__right')}, {m_kind})",
                    f"{right_cols} = Table.ColumnNames({right_ident})",
                    f"{out_cols} = List.Transform({right_cols}, each "
                    f"if List.Contains({{{colliding_m}}}, _) then "
                    f'{m_string("__rk_")} & _ else if List.Contains('
                    f"Table.ColumnNames({left_ident}), _) then _ & "
                    f"{m_string('_Right')} else _)",
                    f"{expanded} = Table.ExpandTableColumn({joined}, {m_string('__right')}, "
                    f"{right_cols}, {out_cols})",
                ]
            )
            current = expanded
            for idx, key_col in enumerate(colliding_keys, start=1):
                tmp_key = f"__rk_{key_col}"
                coalesced_col = f"__ck_{key_col}"
                merged_key = _unique_m_step(f"{name}_key{idx}", used_step_names)
                steps.append(
                    f"{merged_key} = Table.RenameColumns(Table.RemoveColumns("
                    f"Table.AddColumn({current}, {m_string(coalesced_col)}, each "
                    f"Record.Field(_, {m_string(key_col)}) ?? "
                    f"Record.Field(_, {m_string(tmp_key)})), "
                    f"{{{m_string(key_col)}, {m_string(tmp_key)}}}), "
                    f"{{{{{m_string(coalesced_col)}, {m_string(key_col)}}}}})"
                )
                current = merged_key
            steps.append(f"{name} = {current}")
            return steps, name
        drop_right_m = ", ".join(m_string(k) for k in colliding_keys)
        steps.extend(
            [
                f"{joined} = Table.NestedJoin({left_ident}, {{{left_keys_m}}}, "
                f"{right_ident}, {{{right_keys_m}}}, {m_string('__right')}, {m_kind})",
                (
                    f"{right_cols} = List.RemoveItems(Table.ColumnNames({right_ident}), "
                    f"{{{drop_right_m}}})"
                    if colliding_keys
                    else f"{right_cols} = Table.ColumnNames({right_ident})"
                ),
                f"{out_cols} = List.Transform({right_cols}, each if List.Contains("
                f"Table.ColumnNames({left_ident}), _) then _ & {m_string('_Right')} else _)",
                f"{name} = Table.ExpandTableColumn({joined}, {m_string('__right')}, "
                f"{right_cols}, {out_cols})",
            ]
        )
        return steps, name
    if len(sources) != 1:
        return None
    rename_steps, current_src = _apply_m_port_renames(
        sources[0], name, edges_in, node_map, used_step_names
    )
    if node.operation in {"source_qualifier", "xml_source_qualifier"}:
        sql_override = str(node.properties.get("Sql Query") or "").strip()
        user_join = str(node.properties.get("User Defined Join") or "").strip()
        if sql_override or user_join:
            return None
        steps = list(rename_steps)
        previous = current_src
        source_filter = str(node.properties.get("Source Filter") or "").strip()
        if source_filter:
            translated = _translate_powercenter_condition(source_filter, "dataflow")
            if translated is None:
                return None
            step = _unique_m_step(f"{name}_filtered", used_step_names)
            steps.append(f"{step} = Table.SelectRows({previous}, each {translated})")
            previous = step
        if str(node.properties.get("Select Distinct") or "").strip().upper() == "YES":
            step = _unique_m_step(f"{name}_distinct", used_step_names)
            steps.append(f"{step} = Table.Distinct({previous})")
            previous = step
        return steps, previous
    if node.operation == "target":
        return rename_steps, current_src
    if node.operation == "expression":
        fields = _expression_fields(node, "dataflow")
        if fields is None:
            return None
        steps = list(rename_steps)
        previous = current_src
        if not fields:
            return steps, previous
        local_vars = [v for v in _local_variable_names(node) if any(f == v for f, _ in fields)]
        for index, (field, expression) in enumerate(fields, start=1):
            is_final = index == len(fields) and not local_vars
            step = (
                name
                if is_final
                else _unique_m_step(f"{name}_{index}", used_step_names)
            )
            steps.append(
                f"{step} = Table.AddColumn("
                f"{previous}, {m_string(field)}, each {expression})"
            )
            previous = step
        if local_vars:
            dropped = ", ".join(m_string(v) for v in local_vars)
            steps.append(
                f"{name} = Table.RemoveColumns({previous}, {{{dropped}}}, MissingField.Ignore)"
            )
            previous = name
        return steps, previous
    if node.operation == "aggregator":
        expression_types = _string_map(
            node.properties.get("port_expression_types")
        )
        group_fields = [
            port.name
            for port in node.ports
            if expression_types.get(port.name) == "GROUPBY"
        ]
        agg_ports = [
            port
            for port in node.ports
            if port.direction != "input" and port.name not in group_fields
        ]
        if not agg_ports:
            if not group_fields:
                return None
            columns = ", ".join(m_string(field) for field in group_fields)
            return (
                [
                    *rename_steps,
                    f"{name} = Table.Distinct(Table.SelectColumns({current_src}, "
                    f"{{{columns}}}))",
                ],
                name,
            )
        m_aggs: list[str] = []
        for port in agg_ports:
            if not port.expression:
                return None
            translated_agg = _translate_powercenter_agg(port.expression, "dataflow")
            if translated_agg is None:
                return None
            m_aggs.append("{" + f"{m_string(port.name)}, each {translated_agg}, type any" + "}")
        group_cols = ", ".join(m_string(field) for field in group_fields)
        agg_spec = ", ".join(m_aggs)
        return (
            [
                *rename_steps,
                f"{name} = Table.Group({current_src}, {{{group_cols}}}, {{{agg_spec}}})",
            ],
            name,
        )
    if node.operation == "custom_transformation":
        if not _sql_query(node):
            return None
        return (
            [
                *rename_steps,
                f"{name} = Record.Field(SqlTransformBindings, {m_string(key)})"
                f"({current_src})",
            ],
            name,
        )
    if node.operation == "filter":
        condition = _condition(node)
        translated = _translate_powercenter_condition(condition, "dataflow")
        if translated is None:
            return None
        return (
            [
                *rename_steps,
                f"{name} = Table.SelectRows({current_src}, each {translated})",
            ],
            name,
        )
    raise AssertionError(f"Unexpected supported operation for {name}: {node.operation}")


def _notebook_router_statements(
    node: EtlNode,
    base_name: str,
    sources: list[str],
    *,
    incoming_edges: list[EtlEdge] | None = None,
    by_id: dict[str, EtlNode] | None = None,
    used_names_global: set[str] | None = None,
    binding_key: str | None = None,
) -> tuple[list[str], list[tuple[str, str]], bool] | None:
    if not sources:
        return None
    edges_in = incoming_edges or []
    reserved = used_names_global if used_names_global is not None else set()
    raw_groups = node.properties.get("router_groups")
    if not isinstance(raw_groups, list):
        return None
    groups = [
        {
            "name": str(group.get("name", "")),
            "type": str(group.get("type", "")),
            "expression": str(group.get("expression", "")),
        }
        for group in raw_groups
        if isinstance(group, dict)
        and str(group.get("type", "")).startswith("OUTPUT")
        and str(group.get("name", ""))
    ]
    if not groups:
        return None
    if len(sources) == 1:
        translated_conditions: list[str] = []
        native_ok = True
        for group in groups:
            if group["type"] == "OUTPUT/DEFAULT":
                continue
            cond = _translate_powercenter_condition(group["expression"], "notebook")
            if cond is None:
                native_ok = False
                break
            translated_conditions.append(cond)
        if native_ok:
            src_expr = _apply_pyspark_port_renames(
                sources[0], edges_in, by_id or {}
            )
            port_groups = _string_map(node.properties.get("port_groups"))
            ref_fields = _string_map(node.properties.get("port_ref_fields"))
            statements: list[str] = []
            outputs: list[tuple[str, str]] = []
            used_names: set[str] = set()
            for group in groups:
                group_name = group["name"]
                if group["type"] == "OUTPUT/DEFAULT":
                    if translated_conditions:
                        combined = " | ".join(
                            f"F.coalesce({c}, F.lit(False))" for c in translated_conditions
                        )
                        cond_expr = f"~({combined})"
                    else:
                        cond_expr = "F.lit(True)"
                else:
                    cond_expr = _translate_powercenter_condition(
                        group["expression"], "notebook"
                    ) or "F.lit(True)"
                suffix = re.sub(r"[^A-Za-z0-9_]+", "_", group_name).strip("_").casefold()
                query_name = f"{base_name}_{suffix or 'route'}"
                if query_name in used_names:
                    query_name = f"{query_name}_{len(used_names) + 1}"
                used_names.add(query_name)
                stmt = f"{query_name} = {src_expr}.filter({cond_expr})"
                for port in node.ports:
                    if (
                        port.direction == "output"
                        and port_groups.get(port.name) == group_name
                        and port.name in ref_fields
                        and port.name != ref_fields[port.name]
                    ):
                        stmt += (
                            f".withColumn({json.dumps(port.name)}, "
                            f"F.col({json.dumps(ref_fields[port.name])}))"
                        )
                statements.append(stmt)
                outputs.append((group_name, query_name))
            return statements, outputs, False

    routes_name = _unique_m_step(f"{base_name}_routes", reserved)
    arguments = ", ".join(sources)
    key = binding_key or node.native_id
    statements = [
        f'{routes_name} = require_transform({json.dumps(key)})({arguments})'
    ]
    outputs = []
    used_names = set()
    for group in groups:
        group_name = group["name"]
        suffix = re.sub(r"[^A-Za-z0-9_]+", "_", group_name).strip("_").casefold()
        query_name = f"{base_name}_{suffix or 'route'}"
        if query_name in used_names:
            query_name = f"{query_name}_{len(used_names) + 1}"
        used_names.add(query_name)
        statements.append(f"{query_name} = {routes_name}[{json.dumps(group_name)}]")
        outputs.append((group_name, query_name))
    return statements, outputs, True


def _notebook_statements(
    node: EtlNode,
    name: str,
    sources: list[str],
    *,
    incoming_edges: list[EtlEdge] | None = None,
    by_id: dict[str, EtlNode] | None = None,
    source_names: dict[str, str] | None = None,
    route_names: dict[tuple[str, str], str] | None = None,
    used_py_names: set[str] | None = None,
    binding_key: str | None = None,
) -> list[str] | None:
    key = binding_key or node.native_id
    node_map = by_id or {}
    edges_in = incoming_edges or []
    reserved = used_py_names if used_py_names is not None else set()
    if node.operation == "source":
        path_name = _unique_m_step(f"{name}_path", reserved)
        return [
            f"{path_name} = source_paths.get({key!r})",
            (
                f"if not {path_name}: raise ValueError("
                f'"Configure source_paths[{key!r}] before running")'
            ),
            f"{name} = _read_source({path_name})",
        ]
    if node.operation == "joiner":
        source_for_edge: dict[int, str] = {}
        if source_names is not None:
            for index, edge in enumerate(edges_in):
                up = node_map.get(edge.source)
                if up is not None and up.operation == "router" and route_names is not None:
                    groups = _string_map(up.properties.get("port_groups"))
                    grp = groups.get(edge.source_port or "")
                    qname = route_names.get((up.native_id, grp or ""))
                    if qname:
                        source_for_edge[index] = qname
                elif edge.source in source_names:
                    source_for_edge[index] = source_names[edge.source]
        spec = _resolve_joiner_spec(node, sources, edges_in, source_for_edge)
        if spec is None:
            return None
        left_src, right_src, left_keys, right_keys, py_how, _m_kind, left_edges, right_edges = spec
        left_var = _unique_m_step(f"{name}_left", reserved)
        right_raw_var = _unique_m_step(f"{name}_right_raw", reserved)
        right_map_var = _unique_m_step(f"{name}_right_map", reserved)
        right_var = _unique_m_step(f"{name}_right", reserved)
        left_expr = _apply_pyspark_port_renames(left_src, left_edges, node_map)
        right_expr = _apply_pyspark_port_renames(right_src, right_edges, node_map)
        colliding_keys = [
            rk for lk, rk in zip(left_keys, right_keys, strict=True) if lk == rk
        ]
        # Disambiguate colliding right keys (__rk_<k>) and colliding non-key columns (<c>_Right)
        lines = [
            f"{left_var} = {left_expr}",
            f"{right_raw_var} = {right_expr}",
            f"{right_map_var} = {{c: ('__rk_' + c if c in {colliding_keys!r} "
            f"else (c + '_Right' if c in set({left_var}.columns) else c)) "
            f"for c in {right_raw_var}.columns}}",
            f"{right_var} = {right_raw_var}.toDF("
            f"*[{right_map_var}[c] for c in {right_raw_var}.columns])",
        ]
        conditions = " & ".join(
            f"({left_var}[{json.dumps(lk)}] == {right_var}[{right_map_var}[{json.dumps(rk)}]])"
            for lk, rk in zip(left_keys, right_keys, strict=True)
        )
        join_stmt = f"{left_var}.join({right_var}, {conditions}, {py_how!r})"
        if colliding_keys:
            if py_how == "outer":
                for key_col in colliding_keys:
                    tmp_key = f"__rk_{key_col}"
                    join_stmt += (
                        f".withColumn({json.dumps(key_col)}, "
                        f"F.coalesce(F.col({json.dumps(key_col)}), "
                        f"F.col({json.dumps(tmp_key)})))"
                    )
            tmp_drops = [f"__rk_{k}" for k in colliding_keys]
            join_stmt += f".drop(*{json.dumps(tmp_drops)})"
        lines.append(f"{name} = {join_stmt}")
        return lines
    if len(sources) != 1:
        return None
    src_expr = _apply_pyspark_port_renames(sources[0], edges_in, node_map)
    if node.operation in {"source_qualifier", "xml_source_qualifier"}:
        sql_override = str(node.properties.get("Sql Query") or "").strip()
        user_join = str(node.properties.get("User Defined Join") or "").strip()
        if sql_override or user_join:
            return None
        stmt = src_expr
        source_filter = str(node.properties.get("Source Filter") or "").strip()
        if source_filter:
            translated = _translate_powercenter_condition(source_filter, "notebook")
            if translated is None:
                return None
            stmt += f".filter({translated})"
        if str(node.properties.get("Select Distinct") or "").strip().upper() == "YES":
            stmt += ".distinct()"
        return [f"{name} = {stmt}"]
    if node.operation == "target":
        return [f"{name} = {src_expr}"]
    if node.operation == "expression":
        fields = _expression_fields(node, "notebook")
        if fields is None:
            return None
        statement = f"{name} = {src_expr}"
        for field, expression in fields:
            statement += f".withColumn({json.dumps(field)}, {expression})"
        local_vars = [v for v in _local_variable_names(node) if any(f == v for f, _ in fields)]
        if local_vars:
            statement += f".drop(*{json.dumps(local_vars)})"
        return [statement]
    if node.operation == "aggregator":
        expression_types = _string_map(
            node.properties.get("port_expression_types")
        )
        group_fields = [
            port.name
            for port in node.ports
            if expression_types.get(port.name) == "GROUPBY"
        ]
        agg_ports = [
            port
            for port in node.ports
            if port.direction != "input" and port.name not in group_fields
        ]
        if not agg_ports:
            if not group_fields:
                return None
            columns = ", ".join(json.dumps(field) for field in group_fields)
            return [f"{name} = {src_expr}.select({columns}).dropDuplicates()"]
        py_aggs: list[str] = []
        for port in agg_ports:
            if not port.expression:
                return None
            translated_agg = _translate_powercenter_agg(port.expression, "notebook")
            if translated_agg is None:
                return None
            py_aggs.append(f"{translated_agg}.alias({json.dumps(port.name)})")
        agg_spec = ", ".join(py_aggs)
        if group_fields:
            return [f"{name} = {src_expr}.groupBy(*{json.dumps(group_fields)}).agg({agg_spec})"]
        return [f"{name} = {src_expr}.agg({agg_spec})"]
    if node.operation == "filter":
        translated = _translate_powercenter_condition(_condition(node), "notebook")
        return [f"{name} = {src_expr}.filter({translated})"] if translated else None
    return None


def _string_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(item)
        for key, item in value.items()
        if isinstance(item, str)
    }


def _sql_query(node: EtlNode) -> str | None:
    metadata = _string_map(node.properties.get("metadata_extensions"))
    query = metadata.get("SQL_Query", "").strip()
    return query or None


def _condition(node: EtlNode) -> str:
    for key in ("condition", "Filter Condition", "filterCondition"):
        value = node.properties.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _expression_fields(
    node: EtlNode,
    target: Literal["dataflow", "notebook"],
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
        translated = _translate_powercenter_expression(expression, target)
        if translated is None:
            return None
        fields.append((port.name, translated))
    return fields


def _translate_powercenter_expression(
    expression: str,
    target: Literal["dataflow", "notebook"],
) -> str | None:
    value = expression.strip()
    if value.casefold() == "sysdate":
        return "DateTime.LocalNow()" if target == "dataflow" else "F.current_timestamp()"

    string_match = re.fullmatch(r"'([^']*)'|\"([^\"]*)\"", value)
    if string_match:
        raw = (
            string_match.group(1)
            if string_match.group(1) is not None
            else string_match.group(2)
        )
        return m_string(raw) if target == "dataflow" else f"F.lit({json.dumps(raw)})"

    if re.fullmatch(r"-?\d+(?:\.\d+)?", value):
        return value if target == "dataflow" else f"F.lit({value})"

    if value.casefold() == "null":
        return "null" if target == "dataflow" else "F.lit(None)"

    iif_arguments = _function_arguments(value, "IIF")
    if iif_arguments is not None and len(iif_arguments) == 3:
        condition = _translate_powercenter_condition(iif_arguments[0], target)
        when_true = _translate_powercenter_expression(iif_arguments[1], target)
        when_false = _translate_powercenter_expression(iif_arguments[2], target)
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

    basename = re.fullmatch(
        r"(?i)SUBSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
        r"INSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*'/'\s*,\s*-1\s*,\s*1\s*\)"
        r"\s*\+\s*1\s*\)",
        value,
    )
    if basename and basename.group(1) == basename.group(2):
        field_name = basename.group(1)
        if target == "dataflow":
            return (
                "List.Last(Text.Split("
                f'Text.From(Record.Field(_, "{field_name}")), "/"))'
            )
        return f'F.element_at(F.split(F.col("{field_name}"), "/"), -1)'

    file_date = re.fullmatch(
        r"(?i)SUBSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
        r"INSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*'_'\s*,\s*-1\s*,\s*1\s*\)"
        r"\s*\+\s*1\s*,\s*"
        r"INSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*'\.'\s*,\s*1\s*,\s*1\s*\)"
        r"\s*-\s*INSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*'_'\s*,\s*-1\s*,\s*1\s*\)"
        r"\s*-\s*1\s*\)",
        value,
    )
    if file_date and len(set(file_date.groups())) == 1:
        field_name = file_date.group(1)
        if target == "dataflow":
            return (
                "Text.BeforeDelimiter(List.Last(Text.Split("
                f'Text.From(Record.Field(_, "{field_name}")), "_")), ".")'
            )
        return (
            f'F.split(F.element_at(F.split(F.col("{field_name}"), "_"), -1), '
            r'"\\.").getItem(0)'
        )

    path_segment = re.fullmatch(
        r"(?i)SUBSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
        r"INSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*'/'\s*,\s*-1\s*,\s*3\s*\)"
        r"\s*\+\s*1\s*,\s*"
        r"INSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*'/'\s*,\s*-1\s*,\s*2\s*\)"
        r"\s*-\s*INSTR\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*'/'\s*,\s*-1\s*,\s*3\s*\)"
        r"\s*-\s*1\s*\)",
        value,
    )
    if path_segment and len(set(path_segment.groups())) == 1:
        field_name = path_segment.group(1)
        if target == "dataflow":
            return (
                "let Segments = Text.Split("
                f'Text.From(Record.Field(_, "{field_name}")), "/") '
                "in Segments{List.Count(Segments) - 3}"
            )
        return f'F.element_at(F.split(F.col("{field_name}"), "/"), -3)'

    field = _trimmed_field(value)
    if field is not None:
        if target == "dataflow":
            return f'Text.Trim(Text.From(Record.Field(_, "{field}")))'
        return f'F.trim(F.col("{field}"))'

    date_match = re.fullmatch(
        r"(?i)to_date\(\s*(.+?)\s*,\s*['\"]DD-MON-YYYY['\"]\s*\)",
        value,
    )
    if date_match:
        date_source = date_match.group(1).strip()
        date_field = _trimmed_field(date_source) or (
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

    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        if target == "dataflow":
            return f'Record.Field(_, "{value}")'
        return f'F.col("{value}")'
    return translate_expression_ast(value, target)


def _function_arguments(value: str, name: str) -> list[str] | None:
    prefix = f"{name}("
    if not value.upper().startswith(prefix) or not value.endswith(")"):
        return None
    content = value[len(prefix) : -1]
    arguments: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    for index, character in enumerate(content):
        if quote is not None:
            if character == quote:
                quote = None
            continue
        if character in {"'", '"'}:
            quote = character
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == "," and depth == 0:
            arguments.append(content[start:index].strip())
            start = index + 1
    if quote is not None or depth != 0:
        return None
    arguments.append(content[start:].strip())
    return arguments


def _trimmed_field(expression: str) -> str | None:
    match = re.fullmatch(
        r"(?i)LTRIM\(\s*RTRIM\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*\)",
        expression.strip(),
    )
    if match:
        return match.group(1)
    match = re.fullmatch(
        r"(?i)RTRIM\(\s*LTRIM\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*\)",
        expression.strip(),
    )
    return match.group(1) if match else None


def _translate_powercenter_condition(
    expression: str,
    target: Literal["dataflow", "notebook"],
) -> str | None:
    value = expression.strip()
    parts = re.split(r"(?i)\s+AND\s+", value)
    if len(parts) > 1:
        translated = [
            _translate_powercenter_condition(part, target) for part in parts
        ]
        if any(part is None for part in translated):
            return None
        operator = " and " if target == "dataflow" else " & "
        return operator.join(f"({part})" for part in translated if part is not None)

    not_null = re.fullmatch(
        r"(?i)NOT\(\s*ISNULL\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*\)",
        value,
    )
    if not_null:
        field = not_null.group(1)
        if target == "dataflow":
            return f'Record.Field(_, "{field}") <> null'
        return f'F.col("{field}").isNotNull()'

    is_null = re.fullmatch(
        r"(?i)ISNULL\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)",
        value,
    )
    if is_null:
        field = is_null.group(1)
        if target == "dataflow":
            return f'Record.Field(_, "{field}") = null'
        return f'F.col("{field}").isNull()'
    cond_result = _translate_condition(value, target)
    if cond_result is not None:
        return cond_result
    return translate_expression_ast(value, target)


def _translate_condition(
    expression: str,
    target: Literal["dataflow", "notebook"],
) -> str | None:
    match = re.fullmatch(
        r"\[?([A-Za-z_][A-Za-z0-9_]*)\]?\s*(>=|<=|!=|==|=|>|<)\s*"
        r"(?:'([^']*)'|\"([^\"]*)\"|(-?\d+(?:\.\d+)?))",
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


def _topological_nodes(graph: EtlGraph) -> list[EtlNode] | None:
    by_id = {node.native_id: node for node in graph.nodes}
    incoming = dict.fromkeys(by_id, 0)
    outgoing: dict[str, list[str]] = {identity: [] for identity in by_id}
    for edge in graph.edges:
        incoming[edge.target] += 1
        outgoing[edge.source].append(edge.target)
    order_index = {node.native_id: index for index, node in enumerate(graph.nodes)}
    queue = sorted(
        (identity for identity, count in incoming.items() if count == 0),
        key=order_index.__getitem__,
    )
    ordered: list[EtlNode] = []
    while queue:
        identity = queue.pop(0)
        ordered.append(by_id[identity])
        for target in outgoing[identity]:
            incoming[target] -= 1
            if incoming[target] == 0:
                queue.append(target)
                queue.sort(key=order_index.__getitem__)
    return ordered if len(ordered) == len(graph.nodes) else None


def _query_names(
    nodes: list[EtlNode],
    *,
    prefix: str | None = None,
) -> dict[str, str]:
    names: dict[str, str] = {}
    used: set[str] = set()
    for node in nodes:
        base = re.sub(r"[^A-Za-z0-9_]+", "_", node.name).strip("_").casefold()
        if not base:
            base = "stage"
        if prefix:
            base = f"{prefix}_{base}"
        elif base[0].isdigit():
            base = f"stage_{base}"
        name = base if base not in used else f"{base}_{node.native_id}"
        used.add(name)
        names[node.native_id] = name
    return names


def _fail_closed_m(candidate: EtlCompiledCandidate) -> EtlCompiledCandidate:
    """Scaffold dataflow output whose Power Query text is not lexically valid."""
    if (
        candidate.target != "dataflow"
        or candidate.validation_state != "generated_unvalidated"
        or m_text_is_well_formed(candidate.code)
    ):
        return candidate
    message = "Generated Power Query M is not well-formed"
    return EtlCompiledCandidate(
        asset_id=candidate.asset_id,
        name=candidate.name,
        target=candidate.target,
        validation_state="scaffold",
        deployable=False,
        runtime_ready=False,
        code=message,
        diagnostics=(*candidate.diagnostics, message),
        required_bindings=candidate.required_bindings,
    )


def _scaffold(
    asset: EtlAsset,
    target: CompilationTarget,
    diagnostic: str,
) -> EtlCompiledCandidate:
    return EtlCompiledCandidate(
        asset_id=asset.native_id,
        name=asset.name,
        target=target,
        validation_state="scaffold",
        deployable=False,
        runtime_ready=False,
        code="",
        diagnostics=(diagnostic,),
        required_bindings=("manual implementation for unsupported ETL semantics",),
    )

