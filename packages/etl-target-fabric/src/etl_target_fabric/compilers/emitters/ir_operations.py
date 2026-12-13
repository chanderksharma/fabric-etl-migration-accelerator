"""Per-operation emitters for the bounded neutral-IR (PowerCenter subset) compiler."""

from __future__ import annotations

import json
import re

from etl_migration_core.contracts.ir import EtlNode
from etl_target_fabric.compilers.emitters.base import (
    DataflowSteps,
    EmitterContext,
    EmitterRegistry,
    NotebookStatements,
    OperationEmitter,
    RoutePlan,
    Unsupported,
)
from etl_target_fabric.compilers.emitters.ir_support import (
    apply_m_port_renames,
    apply_pyspark_port_renames,
    expression_fields,
    filter_condition,
    local_variable_names,
    resolve_joiner_spec,
    sql_query,
    string_map,
    translate_powercenter_agg,
    translate_powercenter_condition,
)
from etl_target_fabric.compilers.m_literals import m_string

_DEFAULT_ROUTE = "OUTPUT/DEFAULT"


class _Emitter:
    """Defaults shared by every IR emitter."""

    operation: str = ""
    notebook_binding_fallback: bool = True

    def emit_dataflow(self, ctx: EmitterContext, node: EtlNode) -> DataflowSteps | Unsupported:
        return ctx.unsupported(node)

    def emit_notebook(
        self, ctx: EmitterContext, node: EtlNode
    ) -> NotebookStatements | Unsupported:
        return ctx.unsupported(node)


class _SingleInputEmitter(_Emitter):
    """Operations with exactly one input stream whose port mappings are applied first."""

    def emit_dataflow(self, ctx: EmitterContext, node: EtlNode) -> DataflowSteps | Unsupported:
        if len(ctx.sources) != 1:
            return ctx.unsupported(node)
        rename_steps, current = apply_m_port_renames(
            ctx.sources[0], ctx.name, ctx.incoming_edges, ctx.by_id, ctx.used_names
        )
        return self.dataflow_body(ctx, node, rename_steps, current)

    def emit_notebook(
        self, ctx: EmitterContext, node: EtlNode
    ) -> NotebookStatements | Unsupported:
        if len(ctx.sources) != 1:
            return ctx.unsupported(node)
        source = apply_pyspark_port_renames(ctx.sources[0], ctx.incoming_edges, ctx.by_id)
        return self.notebook_body(ctx, node, source)

    def dataflow_body(
        self, ctx: EmitterContext, node: EtlNode, rename_steps: list[str], current: str
    ) -> DataflowSteps | Unsupported:
        return ctx.unsupported(node)

    def notebook_body(
        self, ctx: EmitterContext, node: EtlNode, source: str
    ) -> NotebookStatements | Unsupported:
        return ctx.unsupported(node)


class SourceEmitter(_Emitter):
    operation = "source"

    def emit_dataflow(self, ctx: EmitterContext, node: EtlNode) -> DataflowSteps | Unsupported:
        name = ctx.name
        return DataflowSteps(
            [f"{name} = Record.Field(SourceBindings, {m_string(ctx.binding_key)})"], name
        )

    def emit_notebook(
        self, ctx: EmitterContext, node: EtlNode
    ) -> NotebookStatements | Unsupported:
        name, key = ctx.name, ctx.binding_key
        path_name = ctx.unique(f"{name}_path")
        message = "Configure source_paths[" + repr(key) + "] before running"
        return NotebookStatements(
            [
                f"{path_name} = source_paths.get({key!r})",
                f"if not {path_name}: raise ValueError({message!r})",
                f"{name} = _read_source({path_name})",
            ]
        )


class SourceQualifierEmitter(_SingleInputEmitter):
    operation = "source_qualifier"

    @staticmethod
    def _has_sql_override(node: EtlNode) -> bool:
        sql_override = str(node.properties.get("Sql Query") or "").strip()
        user_join = str(node.properties.get("User Defined Join") or "").strip()
        return bool(sql_override or user_join)

    @staticmethod
    def _source_filter(node: EtlNode) -> str:
        return str(node.properties.get("Source Filter") or "").strip()

    @staticmethod
    def _distinct(node: EtlNode) -> bool:
        return str(node.properties.get("Select Distinct") or "").strip().upper() == "YES"

    def dataflow_body(
        self, ctx: EmitterContext, node: EtlNode, rename_steps: list[str], current: str
    ) -> DataflowSteps | Unsupported:
        if self._has_sql_override(node):
            return ctx.unsupported(node)
        steps = list(rename_steps)
        previous = current
        source_filter = self._source_filter(node)
        if source_filter:
            translated = translate_powercenter_condition(source_filter, "dataflow")
            if translated is None:
                return ctx.unsupported(node)
            step = ctx.unique(f"{ctx.name}_filtered")
            steps.append(f"{step} = Table.SelectRows({previous}, each {translated})")
            previous = step
        if self._distinct(node):
            step = ctx.unique(f"{ctx.name}_distinct")
            steps.append(f"{step} = Table.Distinct({previous})")
            previous = step
        return DataflowSteps(steps, previous)

    def notebook_body(
        self, ctx: EmitterContext, node: EtlNode, source: str
    ) -> NotebookStatements | Unsupported:
        if self._has_sql_override(node):
            return ctx.unsupported(node)
        parts = [source]
        source_filter = self._source_filter(node)
        if source_filter:
            translated = translate_powercenter_condition(source_filter, "notebook")
            if translated is None:
                return ctx.unsupported(node)
            parts.append(f".filter({translated})")
        if self._distinct(node):
            parts.append(".distinct()")
        return NotebookStatements([f"{ctx.name} = {''.join(parts)}"])


class XmlSourceQualifierEmitter(SourceQualifierEmitter):
    operation = "xml_source_qualifier"


class TargetEmitter(_SingleInputEmitter):
    operation = "target"

    def dataflow_body(
        self, ctx: EmitterContext, node: EtlNode, rename_steps: list[str], current: str
    ) -> DataflowSteps | Unsupported:
        return DataflowSteps(rename_steps, current)

    def notebook_body(
        self, ctx: EmitterContext, node: EtlNode, source: str
    ) -> NotebookStatements | Unsupported:
        return NotebookStatements([f"{ctx.name} = {source}"])


class ExpressionEmitter(_SingleInputEmitter):
    operation = "expression"

    def dataflow_body(
        self, ctx: EmitterContext, node: EtlNode, rename_steps: list[str], current: str
    ) -> DataflowSteps | Unsupported:
        fields = expression_fields(node, "dataflow")
        if fields is None:
            return ctx.unsupported(node)
        steps = list(rename_steps)
        previous = current
        if not fields:
            return DataflowSteps(steps, previous)
        name = ctx.name
        local_vars = [v for v in local_variable_names(node) if any(f == v for f, _ in fields)]
        for index, (field, expression) in enumerate(fields, start=1):
            is_final = index == len(fields) and not local_vars
            step = name if is_final else ctx.unique(f"{name}_{index}")
            steps.append(
                f"{step} = Table.AddColumn({previous}, {m_string(field)}, each {expression})"
            )
            previous = step
        if local_vars:
            dropped = ", ".join(m_string(v) for v in local_vars)
            steps.append(
                f"{name} = Table.RemoveColumns({previous}, {{{dropped}}}, MissingField.Ignore)"
            )
            previous = name
        return DataflowSteps(steps, previous)

    def notebook_body(
        self, ctx: EmitterContext, node: EtlNode, source: str
    ) -> NotebookStatements | Unsupported:
        fields = expression_fields(node, "notebook")
        if fields is None:
            return ctx.unsupported(node)
        parts = [f"{ctx.name} = {source}"]
        parts.extend(
            f".withColumn({json.dumps(field)}, {expression})" for field, expression in fields
        )
        local_vars = [v for v in local_variable_names(node) if any(f == v for f, _ in fields)]
        if local_vars:
            parts.append(f".drop(*{json.dumps(local_vars)})")
        return NotebookStatements(["".join(parts)])


class AggregatorEmitter(_SingleInputEmitter):
    operation = "aggregator"

    @staticmethod
    def _layout(node: EtlNode) -> tuple[list[str], list[tuple[str, str | None]]]:
        expression_types = string_map(node.properties.get("port_expression_types"))
        group_fields = [
            port.name for port in node.ports if expression_types.get(port.name) == "GROUPBY"
        ]
        agg_ports = [
            (port.name, port.expression)
            for port in node.ports
            if port.direction != "input" and port.name not in group_fields
        ]
        return group_fields, agg_ports

    def dataflow_body(
        self, ctx: EmitterContext, node: EtlNode, rename_steps: list[str], current: str
    ) -> DataflowSteps | Unsupported:
        name = ctx.name
        group_fields, agg_ports = self._layout(node)
        if not agg_ports:
            if not group_fields:
                return ctx.unsupported(node)
            columns = ", ".join(m_string(field) for field in group_fields)
            return DataflowSteps(
                [
                    *rename_steps,
                    f"{name} = Table.Distinct(Table.SelectColumns({current}, {{{columns}}}))",
                ],
                name,
            )
        m_aggs: list[str] = []
        for port_name, expression in agg_ports:
            if not expression:
                return ctx.unsupported(node)
            translated = translate_powercenter_agg(expression, "dataflow")
            if translated is None:
                return ctx.unsupported(node)
            m_aggs.append("{" + f"{m_string(port_name)}, each {translated}, type any" + "}")
        group_cols = ", ".join(m_string(field) for field in group_fields)
        agg_spec = ", ".join(m_aggs)
        return DataflowSteps(
            [
                *rename_steps,
                f"{name} = Table.Group({current}, {{{group_cols}}}, {{{agg_spec}}})",
            ],
            name,
        )

    def notebook_body(
        self, ctx: EmitterContext, node: EtlNode, source: str
    ) -> NotebookStatements | Unsupported:
        name = ctx.name
        group_fields, agg_ports = self._layout(node)
        if not agg_ports:
            if not group_fields:
                return ctx.unsupported(node)
            columns = ", ".join(json.dumps(field) for field in group_fields)
            return NotebookStatements([f"{name} = {source}.select({columns}).dropDuplicates()"])
        py_aggs: list[str] = []
        for port_name, expression in agg_ports:
            if not expression:
                return ctx.unsupported(node)
            translated = translate_powercenter_agg(expression, "notebook")
            if translated is None:
                return ctx.unsupported(node)
            py_aggs.append(f"{translated}.alias({json.dumps(port_name)})")
        agg_spec = ", ".join(py_aggs)
        if group_fields:
            grouped = f"{source}.groupBy(*{json.dumps(group_fields)})"
            return NotebookStatements([f"{name} = {grouped}.agg({agg_spec})"])
        return NotebookStatements([f"{name} = {source}.agg({agg_spec})"])


class FilterEmitter(_SingleInputEmitter):
    operation = "filter"

    def dataflow_body(
        self, ctx: EmitterContext, node: EtlNode, rename_steps: list[str], current: str
    ) -> DataflowSteps | Unsupported:
        translated = translate_powercenter_condition(filter_condition(node), "dataflow")
        if translated is None:
            return ctx.unsupported(node)
        return DataflowSteps(
            [*rename_steps, f"{ctx.name} = Table.SelectRows({current}, each {translated})"],
            ctx.name,
        )

    def notebook_body(
        self, ctx: EmitterContext, node: EtlNode, source: str
    ) -> NotebookStatements | Unsupported:
        translated = translate_powercenter_condition(filter_condition(node), "notebook")
        if not translated:
            return ctx.unsupported(node)
        return NotebookStatements([f"{ctx.name} = {source}.filter({translated})"])


class CustomTransformationEmitter(_SingleInputEmitter):
    """SQL transformations bind to a configured M function; notebooks use a binding."""

    operation = "custom_transformation"

    def dataflow_body(
        self, ctx: EmitterContext, node: EtlNode, rename_steps: list[str], current: str
    ) -> DataflowSteps | Unsupported:
        if not sql_query(node):
            return ctx.unsupported(node)
        binding = f"Record.Field(SqlTransformBindings, {m_string(ctx.binding_key)})"
        return DataflowSteps(
            [*rename_steps, f"{ctx.name} = {binding}({current})"],
            ctx.name,
            binds_sql_transform=True,
        )


class JoinerEmitter(_Emitter):
    operation = "joiner"

    def emit_dataflow(self, ctx: EmitterContext, node: EtlNode) -> DataflowSteps | Unsupported:
        spec = resolve_joiner_spec(node, ctx.sources, ctx.incoming_edges, ctx.edge_sources)
        if spec is None:
            return ctx.unsupported(node)
        left_src, right_src, left_keys, right_keys, _py_how, m_kind, left_edges, right_edges = spec
        name = ctx.name
        steps: list[str] = []
        left_steps, left_ident = apply_m_port_renames(
            left_src, f"{name}_left", left_edges, ctx.by_id, ctx.used_names
        )
        steps.extend(left_steps)
        right_steps, right_ident = apply_m_port_renames(
            right_src, f"{name}_right", right_edges, ctx.by_id, ctx.used_names
        )
        steps.extend(right_steps)
        left_keys_m = ", ".join(m_string(k) for k in left_keys)
        right_keys_m = ", ".join(m_string(k) for k in right_keys)
        colliding_keys = [rk for lk, rk in zip(left_keys, right_keys, strict=True) if lk == rk]
        joined = ctx.unique(f"{name}_joined")
        right_cols = ctx.unique(f"{name}_right_cols")
        out_cols = ctx.unique(f"{name}_out_cols")
        nested_join = (
            f"{joined} = Table.NestedJoin({left_ident}, {{{left_keys_m}}}, "
            f"{right_ident}, {{{right_keys_m}}}, {m_string('__right')}, {m_kind})"
        )
        if m_kind == "JoinKind.FullOuter" and colliding_keys:
            colliding_m = ", ".join(m_string(k) for k in colliding_keys)
            expanded = ctx.unique(f"{name}_expanded")
            steps.extend(
                [
                    nested_join,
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
                merged_key = ctx.unique(f"{name}_key{idx}")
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
            return DataflowSteps(steps, name)
        drop_right_m = ", ".join(m_string(k) for k in colliding_keys)
        steps.extend(
            [
                nested_join,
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
        return DataflowSteps(steps, name)

    def emit_notebook(
        self, ctx: EmitterContext, node: EtlNode
    ) -> NotebookStatements | Unsupported:
        spec = resolve_joiner_spec(node, ctx.sources, ctx.incoming_edges, ctx.edge_sources)
        if spec is None:
            return ctx.unsupported(node)
        left_src, right_src, left_keys, right_keys, py_how, _m_kind, left_edges, right_edges = spec
        name = ctx.name
        left_var = ctx.unique(f"{name}_left")
        right_raw_var = ctx.unique(f"{name}_right_raw")
        right_map_var = ctx.unique(f"{name}_right_map")
        right_var = ctx.unique(f"{name}_right")
        left_expr = apply_pyspark_port_renames(left_src, left_edges, ctx.by_id)
        right_expr = apply_pyspark_port_renames(right_src, right_edges, ctx.by_id)
        colliding_keys = [rk for lk, rk in zip(left_keys, right_keys, strict=True) if lk == rk]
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
        join_parts = [f"{left_var}.join({right_var}, {conditions}, {py_how!r})"]
        if colliding_keys:
            if py_how == "outer":
                join_parts.extend(
                    f".withColumn({json.dumps(key_col)}, "
                    f"F.coalesce(F.col({json.dumps(key_col)}), "
                    f"F.col({json.dumps(f'__rk_{key_col}')})))"
                    for key_col in colliding_keys
                )
            tmp_drops = [f"__rk_{k}" for k in colliding_keys]
            join_parts.append(f".drop(*{json.dumps(tmp_drops)})")
        lines.append(f"{name} = {''.join(join_parts)}")
        return NotebookStatements(lines)


def _output_groups(node: EtlNode) -> list[dict[str, str]] | None:
    raw_groups = node.properties.get("router_groups")
    if not isinstance(raw_groups, list):
        return None
    return [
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


def _route_name(base_name: str, group_name: str, used_names: set[str]) -> str:
    suffix = re.sub(r"[^A-Za-z0-9_]+", "_", group_name).strip("_").casefold()
    query_name = f"{base_name}_{suffix or 'route'}"
    if query_name in used_names:
        query_name = f"{query_name}_{len(used_names) + 1}"
    used_names.add(query_name)
    return query_name


class RouterEmitter(_Emitter):
    """Split one input into a stream per output group.

    Dataflow: one query per group (planned up front so downstream nodes can reference
    each route). Notebook: native filters when every condition translates, otherwise a
    ``require_transform`` binding returning a dict of group DataFrames.
    """

    operation = "router"
    notebook_binding_fallback = False

    def plan_dataflow_routes(self, node: EtlNode, base_name: str) -> list[RoutePlan] | None:
        groups = _output_groups(node)
        if not groups:
            return None
        translated_conditions: list[str] = []
        for group in groups:
            if group["type"] == _DEFAULT_ROUTE:
                continue
            translated = translate_powercenter_condition(group["expression"], "dataflow")
            if translated is None:
                return None
            translated_conditions.append(translated)
        port_groups = string_map(node.properties.get("port_groups"))
        ref_fields = string_map(node.properties.get("port_ref_fields"))
        routes: list[RoutePlan] = []
        used_names: set[str] = set()
        for group in groups:
            condition = (
                "not (" + " or ".join(f"({value})" for value in translated_conditions) + ")"
                if group["type"] == _DEFAULT_ROUTE
                else translate_powercenter_condition(group["expression"], "dataflow")
            )
            if not condition:
                return None
            aliases = tuple(
                (port.name, ref_fields[port.name])
                for port in node.ports
                if port.direction == "output"
                and port_groups.get(port.name) == group["name"]
                and port.name in ref_fields
            )
            query_name = _route_name(base_name, group["name"], used_names)
            routes.append(RoutePlan(group["name"], query_name, aliases, condition))
        return routes

    def emit_dataflow(self, ctx: EmitterContext, node: EtlNode) -> DataflowSteps | Unsupported:
        route = ctx.route
        if route is None or len(ctx.sources) != 1:
            return ctx.unsupported(node)
        route_name = route.name
        rename_steps, current = apply_m_port_renames(
            ctx.sources[0], route_name, ctx.incoming_edges, ctx.by_id, ctx.used_names
        )
        steps: list[str] = list(rename_steps)
        previous = current
        for index, (alias_name, ref_field) in enumerate(route.aliases, start=1):
            step = ctx.unique(f"{route_name}_alias{index}")
            steps.append(
                f"{step} = Table.AddColumn("
                f"{previous}, {m_string(alias_name)}, each Record.Field(_, {m_string(ref_field)}))"
            )
            previous = step
        steps.append(f"{route_name} = Table.SelectRows({previous}, each {route.condition})")
        return DataflowSteps(steps, route_name)

    def emit_notebook(
        self, ctx: EmitterContext, node: EtlNode
    ) -> NotebookStatements | Unsupported:
        sources = ctx.sources
        if not sources:
            return ctx.unsupported(node)
        groups = _output_groups(node)
        if not groups:
            return ctx.unsupported(node)
        base_name = ctx.name
        if len(sources) == 1:
            native = self._native_notebook_routes(ctx, node, groups)
            if native is not None:
                return native
        routes_name = ctx.unique(f"{base_name}_routes")
        arguments = ", ".join(sources)
        binding = f"require_transform({json.dumps(ctx.binding_key)})"
        statements = [f"{routes_name} = {binding}({arguments})"]
        outputs: list[tuple[str, str]] = []
        used_names: set[str] = set()
        for group in groups:
            group_name = group["name"]
            query_name = _route_name(base_name, group_name, used_names)
            statements.append(f"{query_name} = {routes_name}[{json.dumps(group_name)}]")
            outputs.append((group_name, query_name))
        return NotebookStatements(
            statements, route_outputs=tuple(outputs), uses_transform_binding=True
        )

    @staticmethod
    def _native_notebook_routes(
        ctx: EmitterContext, node: EtlNode, groups: list[dict[str, str]]
    ) -> NotebookStatements | None:
        translated_conditions: list[str] = []
        for group in groups:
            if group["type"] == _DEFAULT_ROUTE:
                continue
            cond = translate_powercenter_condition(group["expression"], "notebook")
            if cond is None:
                return None
            translated_conditions.append(cond)
        src_expr = apply_pyspark_port_renames(ctx.sources[0], ctx.incoming_edges, ctx.by_id)
        port_groups = string_map(node.properties.get("port_groups"))
        ref_fields = string_map(node.properties.get("port_ref_fields"))
        statements: list[str] = []
        outputs: list[tuple[str, str]] = []
        used_names: set[str] = set()
        for group in groups:
            group_name = group["name"]
            if group["type"] == _DEFAULT_ROUTE:
                if translated_conditions:
                    combined = " | ".join(
                        f"F.coalesce({c}, F.lit(False))" for c in translated_conditions
                    )
                    cond_expr = f"~({combined})"
                else:
                    cond_expr = "F.lit(True)"
            else:
                cond_expr = (
                    translate_powercenter_condition(group["expression"], "notebook")
                    or "F.lit(True)"
                )
            query_name = _route_name(ctx.name, group_name, used_names)
            parts = [f"{query_name} = {src_expr}.filter({cond_expr})"]
            parts.extend(
                f".withColumn({json.dumps(port.name)}, F.col({json.dumps(ref_fields[port.name])}))"
                for port in node.ports
                if port.direction == "output"
                and port_groups.get(port.name) == group_name
                and port.name in ref_fields
                and port.name != ref_fields[port.name]
            )
            statements.append("".join(parts))
            outputs.append((group_name, query_name))
        return NotebookStatements(statements, route_outputs=tuple(outputs))


def default_ir_registry() -> EmitterRegistry[OperationEmitter]:
    """Return a fresh registry holding every IR operation the compiler supports."""
    return EmitterRegistry(
        [
            SourceEmitter(),
            SourceQualifierEmitter(),
            XmlSourceQualifierEmitter(),
            FilterEmitter(),
            ExpressionEmitter(),
            RouterEmitter(),
            AggregatorEmitter(),
            JoinerEmitter(),
            CustomTransformationEmitter(),
            TargetEmitter(),
        ]
    )


IR_EMITTERS = default_ir_registry()

__all__ = [
    "IR_EMITTERS",
    "AggregatorEmitter",
    "CustomTransformationEmitter",
    "ExpressionEmitter",
    "FilterEmitter",
    "JoinerEmitter",
    "RouterEmitter",
    "SourceEmitter",
    "SourceQualifierEmitter",
    "TargetEmitter",
    "XmlSourceQualifierEmitter",
    "default_ir_registry",
]
