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
from etl_target_fabric.compilers.codegen_common import (
    avoid_reserved,
    parameter_name,
    pipeline_literal,
    safe_identifier,
    unique_name,
)
from etl_target_fabric.compilers.emitters import (
    IR_EMITTERS,
    EmitterContext,
    EmitterRegistry,
    NotebookStatements,
    OperationEmitter,
    RoutePlan,
    StreamSplittingEmitter,
    Unsupported,
)
from etl_target_fabric.compilers.emitters.ir_support import sql_query, string_map
from etl_target_fabric.compilers.m_emit import (
    M_NOT_WELL_FORMED,
    format_m_shared_query,
    m_must_fail_closed,
)

CompilationTarget = Literal["dataflow", "notebook", "pipeline"]
ETL_COMPILER_VERSION = "1.5.0"
SUPPORTED_IR_VERSIONS = (IR_VERSION, EXTENSIBLE_SOURCE_IR_VERSION)
SUPPORTED_MAPPING_OPERATIONS = IR_EMITTERS.operations()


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
            var_prefix = safe_identifier(session_name)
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
                    param_key = parameter_name(var_name)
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
        var_prefix = safe_identifier(session_name)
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
    registry: EmitterRegistry[OperationEmitter] = IR_EMITTERS,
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
            if node.operation not in registry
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
            registry=registry,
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
        emitter = registry.get(node.operation)
        emitted: NotebookStatements | Unsupported | None = None
        if emitter is not None:
            emitted = emitter.emit_notebook(
                EmitterContext(
                    name=name,
                    sources=sources,
                    binding_key=binding_key,
                    incoming_edges=incoming[node.native_id],
                    by_id=by_id,
                    used_names=used_py_names,
                    edge_sources=_notebook_edge_sources(
                        incoming[node.native_id], by_id, names, route_names
                    ),
                ),
                node,
            )
            if isinstance(emitted, Unsupported) and not emitter.notebook_binding_fallback:
                return _scaffold(asset, target, emitted.diagnostic)
        if not isinstance(emitted, NotebookStatements):
            # Unknown or untranslatable operations compile to a binding the notebook
            # requires at runtime, so it fails closed until someone supplies it.
            arguments = ", ".join(sources)
            emitted = NotebookStatements(
                [f"{name} = require_transform({json.dumps(binding_key)})({arguments})"],
                uses_transform_binding=True,
            )
        statements.extend(emitted.statements)
        for group, query_name in emitted.route_outputs:
            route_names[(node.native_id, group)] = query_name
            used_py_names.add(query_name)
        if emitted.uses_transform_binding:
            transform_bindings.append(
                f"transform_bindings[{binding_key!r}] ({node.operation})"
            )
        if isinstance(emitter, StreamSplittingEmitter):
            continue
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
                var_name = parameter_name(raw_name) or f"var_{index}"
                raw_val = str(pair.get("value", ""))
                clean_val = "" if raw_val == "''" else raw_val
                pipeline_variables[var_name] = {"type": "String", "defaultValue": ""}
                activity_name = (
                    node.name
                    if len(pairs) == 1 and node.name not in used_activity_names
                    else f"{node.name}_{safe_identifier(var_name)}"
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
                            "value": pipeline_literal(clean_val),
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
            groups = string_map(source.properties.get("port_groups"))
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


def _dataflow_edge_sources(
    edges: list[EtlEdge],
    by_id: dict[str, EtlNode],
    stream_refs: dict[str, str],
    route_stream_ids: dict[tuple[str, str], str],
) -> dict[int, str]:
    """Map each incoming edge index to the M identifier of the stream feeding it."""
    resolved: dict[int, str] = {}
    for index, edge in enumerate(edges):
        upstream = by_id.get(edge.source)
        if upstream is not None and upstream.operation == "router":
            group = string_map(upstream.properties.get("port_groups")).get(edge.source_port or "")
            sid = route_stream_ids.get((upstream.native_id, group or ""))
            if sid and sid in stream_refs:
                resolved[index] = stream_refs[sid]
        elif edge.source in stream_refs:
            resolved[index] = stream_refs[edge.source]
    return resolved


def _notebook_edge_sources(
    edges: list[EtlEdge],
    by_id: dict[str, EtlNode],
    names: dict[str, str],
    route_names: dict[tuple[str, str], str],
) -> dict[int, str]:
    """Map each incoming edge index to the DataFrame variable feeding it."""
    resolved: dict[int, str] = {}
    for index, edge in enumerate(edges):
        upstream = by_id.get(edge.source)
        if upstream is not None and upstream.operation == "router":
            group = string_map(upstream.properties.get("port_groups")).get(edge.source_port or "")
            query_name = route_names.get((upstream.native_id, group or ""))
            if query_name:
                resolved[index] = query_name
        elif edge.source in names:
            resolved[index] = names[edge.source]
    return resolved


def _compile_dataflow_mapping(
    asset: EtlAsset,
    ordered: list[EtlNode],
    incoming: dict[str, list[EtlEdge]],
    by_id: dict[str, EtlNode],
    names: dict[str, str],
    *,
    key_prefix: str | None = None,
    registry: EmitterRegistry[OperationEmitter] = IR_EMITTERS,
) -> _CompiledMappingFragment | EtlCompiledCandidate:
    stream_order: list[str] = []
    stream_node: dict[str, EtlNode] = {}
    stream_query_name: dict[str, str] = {}
    stream_incoming: dict[str, list[str]] = {}
    stream_outgoing: dict[str, list[str]] = {}
    route_stream_ids: dict[tuple[str, str], str] = {}
    router_plans: dict[str, RoutePlan] = {}

    for node in ordered:
        name = names[node.native_id]
        upstream: list[str] = []
        for edge in incoming[node.native_id]:
            source = by_id[edge.source]
            if source.operation == "router":
                groups = string_map(source.properties.get("port_groups"))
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

        emitter = registry.get(node.operation)
        if isinstance(emitter, StreamSplittingEmitter):
            plans = emitter.plan_dataflow_routes(node, name) if len(upstream) == 1 else None
            if plans is None:
                return _scaffold(
                    asset, "dataflow", EmitterContext.unsupported(node).diagnostic
                )
            for plan in plans:
                sid = f"{node.native_id}::{plan.group}"
                route_stream_ids[(node.native_id, plan.group)] = sid
                router_plans[sid] = plan
                stream_order.append(sid)
                stream_node[sid] = node
                stream_query_name[sid] = plan.name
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
    uses_sql_transforms = any(sql_query(node) for node in ordered)

    for sid in stream_order:
        node = stream_node[sid]
        query_name = stream_query_name[sid]
        sources = [stream_refs[up] for up in stream_incoming[sid]]
        binding_key = f"{key_prefix}/{node.native_id}" if key_prefix else node.native_id
        emitter = registry.get(node.operation)
        if emitter is None:
            return _scaffold(asset, "dataflow", f"Unsupported operations: {node.operation}")
        route = router_plans.get(sid)
        emitted = emitter.emit_dataflow(
            EmitterContext(
                name=query_name,
                sources=sources,
                binding_key=binding_key,
                incoming_edges=incoming[node.native_id],
                by_id=by_id,
                used_names=used_step_names,
                edge_sources=_dataflow_edge_sources(
                    incoming[node.native_id], by_id, stream_refs, route_stream_ids
                ),
                route=route,
            ),
            node,
        )
        if isinstance(emitted, Unsupported):
            return _scaffold(asset, "dataflow", emitted.diagnostic)
        if route is None:
            if node.kind is NodeKind.SOURCE:
                source_bindings.append(f"source_queries[{binding_key!r}]")
            if emitted.binds_sql_transform:
                transform_bindings.append(f"sql_transforms[{binding_key!r}]")
            if node.kind is NodeKind.TARGET:
                outputs.append(query_name)
                destination_bindings.append(f"destinations[{query_name!r}]")
        stream_steps[sid] = emitted.steps
        stream_results[sid] = emitted.result
        stream_refs[sid] = emitted.result if sid in merged_into else query_name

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
                format_m_shared_query(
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
        names[node.native_id] = unique_name(avoid_reserved(base), used, node.native_id)
    return names


def _fail_closed_m(candidate: EtlCompiledCandidate) -> EtlCompiledCandidate:
    """Scaffold dataflow output whose Power Query text is not lexically valid."""
    if not m_must_fail_closed(candidate.target, candidate.validation_state, candidate.code):
        return candidate
    message = M_NOT_WELL_FORMED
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

