"""Per-tool emitters for the bounded Alteryx compiler (``compilers/alteryx.py``).

Each emitter translates one Alteryx tool in two shapes:

* ``emit_dag`` - one node of a supported graph, reading its inputs from named
  DataFrames / M queries and returning an :class:`AlteryxEmission`, or ``None`` when
  the tool configuration is outside compiler coverage (the whole graph then falls back).
* ``emit_linear`` - one step of a single-chain Notebook (``df = df...``) or Dataflow
  (``StepN = ...``) translation, appending diagnostics instead of failing.

The compiler owns graph traversal, naming, query layout, and binding bookkeeping.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Protocol
from xml.etree.ElementTree import Element

from etl_migration_core.sources.alteryx.graph import GraphNode
from etl_target_fabric.compilers.codegen_common import unique_name
from etl_target_fabric.compilers.emitters.alteryx_support import (
    Target,
    apply_m_renames,
    apply_pyspark_renames,
    config_text,
    field_text,
    filter_expression,
    fromstring,
    int_text,
    join_selection_expression,
    m_value,
    required_configuration,
    text_input,
    translate_expression,
)
from etl_target_fabric.compilers.emitters.base import EmitterRegistry
from etl_target_fabric.compilers.m_literals import m_string

InEdge = tuple[str, str, str]
ExtraQuery = tuple[str, list[str], str]

_SOURCE_FILE_KEYS = frozenset({"File", "FormatSpecificOptions", "Passwords"})
_OUTPUT_FILE_KEYS = _SOURCE_FILE_KEYS | {"MultiFile"}
_SELECT_KEYS = frozenset({"OrderChanged", "CommaDecimal", "SelectFields"})


@dataclass(slots=True)
class AlteryxDagContext:
    """State the DAG compiler threads through emission of one tool.

    ``sources`` are the generated names feeding the tool, in input order, and
    ``source_ids`` the matching upstream tool IDs. ``outgoing_anchors`` are the raw origin
    anchors of the tool's outgoing connections. ``used_names`` is shared across the
    whole workflow and updated by :meth:`unique`. ``ordering`` is the sort order
    inherited from the first input.
    """

    node_id: str
    name: str
    target: Target
    sources: list[str]
    source_ids: list[str]
    outgoing_anchors: list[str]
    used_names: set[str]
    ordering: list[tuple[str, str]] = field(default_factory=list)

    @property
    def notebook(self) -> bool:
        return self.target == "notebook"

    @property
    def out_anchors(self) -> set[str]:
        return {anchor.casefold() for anchor in self.outgoing_anchors}

    def unique(self, base: str) -> str:
        """Reserve ``base`` (or ``base_<node id>``) in the shared name set."""
        return unique_name(base, self.used_names, self.node_id)


@dataclass(slots=True)
class AlteryxEmission:
    """Code for one tool in a DAG translation.

    ``reference`` names the tool's primary output; ``anchors`` maps a casefolded output
    anchor to the name holding that stream. ``extra_queries`` are additional Dataflow
    queries ``(name, steps, result)`` for secondary output anchors. ``ordering`` is the
    sort order downstream tools inherit.
    """

    statements: list[str]
    reference: str
    anchors: dict[str, str] = field(default_factory=dict)
    extra_queries: list[ExtraQuery] = field(default_factory=list)
    ordering: list[tuple[str, str]] = field(default_factory=list)
    required_bindings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AlteryxLinearContext:
    """State for one step of a single-chain Notebook translation (``df = df...``).

    Only Notebook output uses the single-chain form; Dataflow always uses the DAG form.
    """

    index: int
    is_last: bool
    statements: list[str]
    diagnostics: list[str]
    required_bindings: list[str]


class AlteryxToolEmitter(Protocol):
    """Translate one Alteryx tool (by casefolded tool name) to each compute target."""

    @property
    def operation(self) -> str: ...

    @property
    def linear_configuration(self) -> frozenset[str] | None:
        """Configuration elements the single-chain path understands; None = no coverage."""
        ...

    def order_inputs(self, in_edges: list[InEdge]) -> list[InEdge] | None: ...

    def emit_dag(
        self, ctx: AlteryxDagContext, node: GraphNode
    ) -> AlteryxEmission | None: ...

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None: ...


class _AlteryxEmitter:
    """Defaults shared by every Alteryx tool emitter."""

    linear_configuration: frozenset[str] | None = None

    def __init__(self, operation: str) -> None:
        self.operation = operation

    def order_inputs(self, in_edges: list[InEdge]) -> list[InEdge] | None:
        return in_edges

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        return None

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        ctx.diagnostics.append(f"Tool {node.id}: {node.name} has no compiler coverage")


def _order_direction(order: str, *, notebook: bool) -> str:
    descending = order.casefold() == "descending"
    if notebook:
        return "desc" if descending else "asc"
    return "Descending" if descending else "Ascending"


def _pyspark_order(specs: list[tuple[str, str]]) -> str:
    return ", ".join(
        f"F.col({json.dumps(name)}).{_order_direction(order, notebook=True)}()"
        for name, order in specs
    )


def _m_order(specs: list[tuple[str, str]]) -> str:
    return ", ".join(
        "{" + f"{m_string(name)}, Order.{_order_direction(order, notebook=False)}" + "}"
        for name, order in specs
    )


def _child_fields(node: GraphNode, key: str) -> list[str]:
    return [item.get("field", "") for item in fromstring(node.configuration.get(key, f"<{key}/>"))]


class TextInputEmitter(_AlteryxEmitter):
    linear_configuration = frozenset({"NumRows", "Fields", "Data"})

    @staticmethod
    def _m_table(fields: list[str], rows: list[list[str | None]]) -> str:
        columns = ", ".join(m_string(name) for name in fields)
        m_rows = ", ".join("{" + ", ".join(m_value(value) for value in row) + "}" for row in rows)
        return f"#table({{{columns}}}, {{{m_rows}}})"

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if ctx.sources:
            return None
        diagnostics: list[str] = []
        fields, rows = text_input(node, diagnostics)
        if diagnostics:
            return None
        if ctx.notebook:
            statement = f"{ctx.name} = spark.createDataFrame({rows!r}, {fields!r})"
        else:
            statement = f"    {ctx.name} = {self._m_table(fields, rows)}"
        return AlteryxEmission([statement], ctx.name)

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        if ctx.index != 0:
            ctx.diagnostics.append("Multiple source nodes are not supported")
        fields, rows = text_input(node, ctx.diagnostics)
        ctx.statements.append(f"df = spark.createDataFrame({rows!r}, {fields!r})")


class FileInputEmitter(_AlteryxEmitter):
    linear_configuration = _SOURCE_FILE_KEYS

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if ctx.sources:
            return None
        name = ctx.name
        if ctx.notebook:
            statements = [
                "source_paths = globals().get('source_paths', {})",
                f"{name}_Path = source_paths.get({node.id!r})",
                f"if not {name}_Path: raise ValueError("
                f"{('Configure source_paths[' + repr(node.id) + '] before running')!r})",
                f"{name} = spark.read.option('header', True)."
                f"option('inferSchema', True).csv({name}_Path)",
            ]
            binding = f"source_paths[{node.id!r}]"
        else:
            statements = [f"    {name} = Record.Field(SourceBindings, {m_string(node.id)})"]
            binding = f"source_queries[{node.id!r}]"
        return AlteryxEmission(statements, name, required_bindings=[binding])

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        if ctx.index != 0:
            ctx.diagnostics.append("Multiple source nodes are not supported")
        ctx.required_bindings.append(f"source_paths[{node.id!r}]")
        ctx.statements.extend(
            [
                "source_paths = globals().get('source_paths', {})",
                f"source_path = source_paths.get({node.id!r})",
                "if not source_path: raise ValueError("
                + repr(f"Configure source_paths[{node.id!r}] before running")
                + ")",
                "df = spark.read.option('header', True).option('inferSchema', True)"
                ".csv(source_path)",
            ]
        )


class FormulaEmitter(_AlteryxEmitter):
    linear_configuration = frozenset({"FormulaFields"})

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        formulas = fromstring(node.configuration.get("FormulaFields", "<FormulaFields/>"))
        if not list(formulas):
            return None
        statements: list[str] = []
        current = ctx.sources[0]
        for formula_index, formula in enumerate(formulas, start=1):
            output = formula.get("field", "")
            translated = translate_expression(formula.get("expression", ""), ctx.target)
            if not output or translated is None:
                return None
            step = (
                ctx.name
                if len(formulas) == 1
                else ctx.unique(f"{ctx.name}_{formula_index}")
            )
            if ctx.notebook:
                statements.append(
                    f"{step} = {current}.withColumn({json.dumps(output)}, {translated})"
                )
            else:
                statements.append(
                    f"    {step} = Table.AddColumn("
                    f"{current}, {m_string(output)}, each {translated})"
                )
            current = step
        return AlteryxEmission(statements, current, ordering=ctx.ordering)

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        formula_xml = required_configuration(node, "FormulaFields", ctx.diagnostics)
        if formula_xml is None:
            return
        for formula in fromstring(formula_xml):
            formula_field = formula.get("field", "")
            expression = formula.get("expression", "")
            translated = translate_expression(expression, "notebook")
            if not formula_field or translated is None:
                ctx.diagnostics.append(
                    f"Tool {node.id}: unsupported formula {formula_field}={expression!r}"
                )
            else:
                ctx.statements.append(
                    f"df = df.withColumn({json.dumps(formula_field)}, {translated})"
                )


@dataclass(frozen=True, slots=True)
class _SelectPlan:
    selected: list[str]
    excluded: list[str]
    renames: dict[str, str]
    wildcard: bool


class SelectEmitter(_AlteryxEmitter):
    linear_configuration = _SELECT_KEYS

    @staticmethod
    def _wildcard_expression(
        source: str, plan: _SelectPlan, *, notebook: bool
    ) -> str:
        if notebook:
            expr = source
            if plan.excluded:
                expr += f".drop(*{json.dumps(plan.excluded)})"
            return apply_pyspark_renames(expr, plan.renames)
        m_expr = source
        if plan.excluded:
            dropped = ", ".join(m_string(name) for name in plan.excluded)
            m_expr = f"Table.RemoveColumns({m_expr}, {{{dropped}}}, MissingField.Ignore)"
        return apply_m_renames(m_expr, plan.renames, ignore_missing=True)

    @staticmethod
    def _selected_expression(source: str, plan: _SelectPlan, *, notebook: bool) -> str:
        if notebook:
            expr = f"{source}.select(*{json.dumps(plan.selected)})"
            return apply_pyspark_renames(expr, plan.renames)
        columns = ", ".join(m_string(name) for name in plan.selected)
        m_expr = f"Table.SelectColumns({source}, {{{columns}}})"
        return apply_m_renames(m_expr, plan.renames, ignore_missing=False)

    @staticmethod
    def _dag_plan(select_fields: Element) -> _SelectPlan | None:
        if any(
            set(item.attrib) - {"field", "selected", "rename"}
            or item.get("selected") not in {"True", "False"}
            or (item.get("field", "").startswith("*") and item.get("field") != "*Unknown")
            or (item.get("field") == "*Unknown" and item.get("rename"))
            for item in select_fields
        ):
            return None
        named = [item for item in select_fields if item.get("field") not in {"*Unknown", ""}]
        return _SelectPlan(
            selected=[item.get("field", "") for item in named if item.get("selected") == "True"],
            excluded=[item.get("field", "") for item in named if item.get("selected") == "False"],
            renames={
                item.get("field", ""): item.get("rename", "")
                for item in named
                if item.get("selected") == "True" and item.get("rename")
            },
            wildcard=any(
                item.get("field") == "*Unknown" and item.get("selected") == "True"
                for item in select_fields
            ),
        )

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        select_fields = fromstring(node.configuration.get("SelectFields", "<SelectFields/>"))
        plan = self._dag_plan(select_fields)
        if plan is None:
            return None
        source, name = ctx.sources[0], ctx.name
        indent = "" if ctx.notebook else "    "
        if plan.wildcard:
            if not plan.excluded and not plan.renames:
                statements = [f"{name} = {source}"] if ctx.notebook else []
                return AlteryxEmission(statements, source, ordering=ctx.ordering)
            expression = self._wildcard_expression(source, plan, notebook=ctx.notebook)
        elif plan.selected:
            expression = self._selected_expression(source, plan, notebook=ctx.notebook)
        else:
            return None
        return AlteryxEmission([f"{indent}{name} = {expression}"], name, ordering=ctx.ordering)

    @staticmethod
    def _linear_plan(node: GraphNode, diagnostics: list[str]) -> _SelectPlan:
        select_fields = fromstring(node.configuration.get("SelectFields", "<SelectFields/>"))
        selected: list[str] = []
        excluded: list[str] = []
        renames: dict[str, str] = {}
        wildcard = False
        for select_field in select_fields:
            field_name = select_field.get("field", "")
            if (
                set(select_field.attrib) - {"field", "selected", "rename"}
                or select_field.get("selected") not in {"True", "False"}
                or (field_name.startswith("*") and field_name != "*Unknown")
            ):
                diagnostics.append(f"Tool {node.id}: unsupported field-selection rules")
            elif field_name == "*Unknown":
                if select_field.get("rename"):
                    diagnostics.append(f"Tool {node.id}: unsupported field-selection rules")
                elif select_field.get("selected") == "True":
                    wildcard = True
            elif select_field.get("selected") == "True":
                selected.append(field_name)
                if select_field.get("rename"):
                    renames[field_name] = select_field.get("rename", "")
            else:
                excluded.append(field_name)
        return _SelectPlan(selected, excluded, renames, wildcard)

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        plan = self._linear_plan(node, ctx.diagnostics)
        if not plan.selected and not plan.wildcard:
            ctx.diagnostics.append(f"Tool {node.id}: explicit selected fields are required")
            return
        if plan.wildcard and not plan.excluded and not plan.renames:
            ctx.statements.append("df = df")
        elif plan.wildcard:
            ctx.statements.append("df = " + self._wildcard_expression("df", plan, notebook=True))
        else:
            ctx.statements.append("df = " + self._selected_expression("df", plan, notebook=True))


class FilterEmitter(_AlteryxEmitter):
    linear_configuration = frozenset({"Expression", "Mode", "Simple"})

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        translated = translate_expression(filter_expression(node), ctx.target)
        if translated is None:
            return None
        source, name = ctx.sources[0], ctx.name
        out_anchors = ctx.out_anchors
        need_true = not out_anchors or any(anchor != "false" for anchor in out_anchors)
        need_false = "false" in out_anchors
        false_expr = (
            f"~F.coalesce({translated}, F.lit(False))"
            if ctx.notebook
            else f"not (({translated}) = true)"
        )
        emission = AlteryxEmission([], name, ordering=ctx.ordering)
        if not need_true:
            emission.statements.append(self._select(ctx, name, source, false_expr))
            emission.anchors["false"] = name
            return emission
        emission.statements.append(self._select(ctx, name, source, translated))
        emission.anchors["true"] = name
        if need_false:
            false_name = ctx.unique(f"{name}_false")
            if ctx.notebook:
                emission.statements.append(f"{false_name} = {source}.filter({false_expr})")
            else:
                emission.extra_queries.append(
                    (
                        false_name,
                        [f"{false_name} = Table.SelectRows({source}, each {false_expr})"],
                        false_name,
                    )
                )
            emission.anchors["false"] = false_name
        return emission

    @staticmethod
    def _select(ctx: AlteryxDagContext, name: str, source: str, condition: str) -> str:
        if ctx.notebook:
            return f"{name} = {source}.filter({condition})"
        return f"    {name} = Table.SelectRows({source}, each {condition})"

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        expression = filter_expression(node)
        translated = translate_expression(expression, "notebook")
        if translated is None:
            ctx.diagnostics.append(f"Tool {node.id}: unsupported filter expression {expression!r}")
        else:
            ctx.statements.append(f"df = df.filter({translated})")


class UniqueEmitter(_AlteryxEmitter):
    linear_configuration = frozenset({"UniqueFields"})

    @staticmethod
    def _emit_duplicates(
        ctx: AlteryxDagContext, step_name: str, fields: list[str], into: list[str]
    ) -> None:
        source = ctx.sources[0]
        if ctx.notebook:
            into.append(
                f"{step_name} = {source}.withColumn('__dup_rn', "
                f"F.row_number().over(Window.partitionBy(*{json.dumps(fields)})"
                ".orderBy(F.monotonically_increasing_id())))"
                ".filter(F.col('__dup_rn') > 1).drop('__dup_rn')"
            )
            return
        grouped = ctx.unique(f"{step_name}_Grouped")
        columns = ", ".join(m_string(name) for name in fields)
        rows_field = m_string("__rows")
        into.extend(
            [
                f"    {grouped} = Table.Group({source}, {{{columns}}}, "
                f"{{{{{rows_field}, each Table.Skip(_, 1), type table}}}})",
                f"    {step_name} = Table.Combine(Table.Column({grouped}, {rows_field}))",
            ]
        )

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        fields = _child_fields(node, "UniqueFields")
        if not fields or any(not name for name in fields):
            return None
        source, name = ctx.sources[0], ctx.name
        out_anchors = ctx.out_anchors
        need_unique = not out_anchors or any(anchor != "duplicates" for anchor in out_anchors)
        need_dups = "duplicates" in out_anchors
        emission = AlteryxEmission([], name)
        if need_unique and need_dups and ctx.notebook:
            ranked_name = ctx.unique(f"{name}_ranked")
            dup_name = ctx.unique(f"{name}_duplicates")
            emission.statements.extend(
                [
                    f"{ranked_name} = {source}.withColumn('__dup_rn', "
                    f"F.row_number().over(Window.partitionBy(*{json.dumps(fields)})"
                    ".orderBy(F.monotonically_increasing_id())))",
                    f"{name} = {ranked_name}.filter(F.col('__dup_rn') == 1).drop('__dup_rn')",
                    f"{dup_name} = {ranked_name}.filter(F.col('__dup_rn') > 1).drop('__dup_rn')",
                ]
            )
            emission.anchors.update(unique=name, duplicates=dup_name)
        elif need_unique:
            if ctx.notebook:
                emission.statements.append(
                    f"{name} = {source}.dropDuplicates({json.dumps(fields)})"
                )
            else:
                columns = ", ".join(m_string(item) for item in fields)
                emission.statements.append(
                    f"    {name} = Table.Distinct({source}, {{{columns}}})"
                )
            emission.anchors["unique"] = name
            if need_dups:
                dup_name = ctx.unique(f"{name}_duplicates")
                dup_steps: list[str] = []
                self._emit_duplicates(ctx, dup_name, fields, dup_steps)
                emission.extra_queries.append((dup_name, dup_steps, dup_name))
                emission.anchors["duplicates"] = dup_name
        else:
            self._emit_duplicates(ctx, name, fields, emission.statements)
            emission.anchors["duplicates"] = name
        return emission

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        unique_xml = required_configuration(node, "UniqueFields", ctx.diagnostics)
        if unique_xml is None:
            return
        names = [item.get("field", "") for item in fromstring(unique_xml)]
        if not names or any(not name for name in names):
            ctx.diagnostics.append(f"Tool {node.id}: invalid unique fields")
        else:
            ctx.statements.append(f"df = df.dropDuplicates({json.dumps(names)})")


class RecordIdEmitter(_AlteryxEmitter):
    linear_configuration = frozenset(
        {"FieldName", "StartValue", "FieldType", "FieldSize", "Position"}
    )

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        output = config_text(node, "FieldName")
        start = int_text(node, "StartValue")
        if not output or start is None:
            return None
        source, name = ctx.sources[0], ctx.name
        if ctx.notebook:
            statement = (
                f"{name} = {source}.withColumn("
                f"{json.dumps(output)}, F.monotonically_increasing_id() + {start})"
            )
        else:
            statement = (
                f"    {name} = Table.AddIndexColumn("
                f"{source}, {m_string(output)}, {start}, 1, Int64.Type)"
            )
        return AlteryxEmission([statement], name)

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        record_field, start = config_text(node, "FieldName"), int_text(node, "StartValue")
        if not record_field or start is None:
            ctx.diagnostics.append(f"Tool {node.id}: invalid RecordID configuration")
        else:
            ctx.statements.append(
                "df = df.withColumn("
                f"{json.dumps(record_field)}, "
                f"F.monotonically_increasing_id() + {start})"
            )


class SampleEmitter(_AlteryxEmitter):
    linear_configuration = frozenset({"Mode", "N", "GroupFields"})

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        count = int_text(node, "N")
        if config_text(node, "Mode") != "First" or count is None:
            return None
        source, name = ctx.sources[0], ctx.name
        return AlteryxEmission(
            [
                f"{name} = {source}.limit({count})"
                if ctx.notebook
                else f"    {name} = Table.FirstN({source}, {count})"
            ],
            name,
        )

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        mode, count = config_text(node, "Mode"), int_text(node, "N")
        if mode != "First" or count is None:
            ctx.diagnostics.append(f"Tool {node.id}: only First N sampling is supported")
        else:
            ctx.statements.append(f"df = df.limit({count})")


class DateTimeEmitter(_AlteryxEmitter):
    linear_configuration = frozenset({"IsFrom", "InputFieldName", "Format", "OutputFieldName"})

    @staticmethod
    def _settings(node: GraphNode) -> tuple[str, str, str] | None:
        source_field = config_text(node, "InputFieldName")
        output_field = config_text(node, "OutputFieldName")
        format_string = config_text(node, "Format")
        if (
            config_text(node, "IsFrom").casefold() != "true"
            or not source_field
            or not output_field
            or not format_string
        ):
            return None
        return source_field, output_field, format_string

    @staticmethod
    def _pyspark(source_field: str, output_field: str, format_string: str) -> str:
        return (
            f"withColumn({json.dumps(output_field)}, "
            f"F.to_date(F.col({json.dumps(source_field)}), "
            f"{json.dumps(format_string)}))"
        )

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        settings = self._settings(node)
        if settings is None:
            return None
        source_field, output_field, format_string = settings
        source, name = ctx.sources[0], ctx.name
        if ctx.notebook:
            statement = f"{name} = {source}.{self._pyspark(*settings)}"
        else:
            statement = (
                f"    {name} = Table.AddColumn("
                f"{source}, {m_string(output_field)}, each "
                f"Date.FromText(Text.From(Record.Field(_, "
                f"{m_string(source_field)})), "
                f"[Format = {m_string(format_string)}]), type date)"
            )
        return AlteryxEmission([statement], name)

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        settings = self._settings(node)
        if settings is None:
            ctx.diagnostics.append(
                f"Tool {node.id}: DateTime conversion is supported only in Notebook"
            )
        else:
            ctx.statements.append(f"df = df.{self._pyspark(*settings)}")


class RegexEmitter(_AlteryxEmitter):
    linear_configuration = frozenset(
        {
            "Field",
            "RegExExpression",
            "CaseInsensitve",
            "Method",
            "Replace",
            "ParseSimple",
            "ParseComplex",
            "Match",
        }
    )

    @staticmethod
    def _invalid(node: GraphNode, source_field: str, pattern: str, outputs: list[str]) -> bool:
        return (
            config_text(node, "Method") != "ParseComplex"
            or not source_field
            or not pattern
            or not outputs
            or any(not output for output in outputs)
        )

    @staticmethod
    def _extract(output: str, source_field: str, pattern: str, group: int) -> str:
        return (
            f"withColumn({json.dumps(output)}, "
            f"F.regexp_extract(F.col({json.dumps(source_field)}), "
            f"{json.dumps(pattern)}, {group}))"
        )

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        source_field = config_text(node, "Field")
        pattern = config_text(node, "RegExExpression")
        outputs = _child_fields(node, "ParseComplex")
        if self._invalid(node, source_field, pattern, outputs):
            return None
        case_insensitive = config_text(node, "CaseInsensitve").casefold() == "true"
        if case_insensitive:
            pattern = "(?i)" + pattern
        name, current = ctx.name, ctx.sources[0]
        statements: list[str] = []
        if ctx.notebook:
            for group, output in enumerate(outputs, start=1):
                step = name if group == len(outputs) else f"{name}_{group}"
                statements.append(
                    f"{step} = {current}.{self._extract(output, source_field, pattern, group)}"
                )
                current = step
            return AlteryxEmission(statements, current)
        if pattern.removeprefix("(?i)") != "([A-Z]+)-([0-9]+)" or len(outputs) != 2:
            return None
        source_value = (
            f"Text.Upper(Text.From(Record.Field(_, {m_string(source_field)})))"
            if case_insensitive
            else f"Text.From(Record.Field(_, {m_string(source_field)}))"
        )
        first_step = ctx.unique(f"{name}_1")
        statements.extend(
            [
                f"    {first_step} = Table.AddColumn("
                f"{current}, {m_string(outputs[0])}, each "
                f"Text.BeforeDelimiter({source_value}, {m_string('-')}), type text)",
                f"    {name} = Table.AddColumn("
                f"{first_step}, {m_string(outputs[1])}, each "
                f"Text.AfterDelimiter({source_value}, {m_string('-')}), type text)",
            ]
        )
        return AlteryxEmission(statements, name)

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        regex_xml = required_configuration(node, "ParseComplex", ctx.diagnostics)
        if regex_xml is None:
            return
        source_field = config_text(node, "Field")
        pattern = config_text(node, "RegExExpression")
        outputs = [item.get("field", "") for item in fromstring(regex_xml)]
        if self._invalid(node, source_field, pattern, outputs):
            ctx.diagnostics.append(
                f"Tool {node.id}: RegEx ParseComplex is supported only in Notebook"
            )
            return
        if config_text(node, "CaseInsensitve").casefold() == "true":
            pattern = "(?i)" + pattern
        for group, output in enumerate(outputs, start=1):
            ctx.statements.append(
                f"df = df.{self._extract(output, source_field, pattern, group)}"
            )


class SortEmitter(_AlteryxEmitter):
    linear_configuration = frozenset({"SortInfo"})

    @staticmethod
    def _specs(sort_xml: str) -> list[tuple[str, str]]:
        return [
            (item.get("field", ""), item.get("order", "Ascending"))
            for item in fromstring(sort_xml)
        ]

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        specs = self._specs(node.configuration.get("SortInfo", "<SortInfo/>"))
        if not specs or any(not name for name, _ in specs):
            return None
        source, name = ctx.sources[0], ctx.name
        statement = (
            f"{name} = {source}.orderBy({_pyspark_order(specs)})"
            if ctx.notebook
            else f"    {name} = Table.Sort({source}, {{{_m_order(specs)}}})"
        )
        return AlteryxEmission([statement], name, ordering=specs)

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        sort_xml = required_configuration(node, "SortInfo", ctx.diagnostics)
        if sort_xml is None:
            return
        specs = self._specs(sort_xml)
        if not specs or any(not name for name, _ in specs):
            ctx.diagnostics.append(f"Tool {node.id}: invalid sort fields")
        else:
            ctx.statements.append(f"df = df.orderBy({_pyspark_order(specs)})")


class MultiRowFormulaEmitter(_AlteryxEmitter):
    """Running sums ``[Row-1:Out] + [Value]`` within groups, in the inherited sort order."""

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        output_field = config_text(node, "CreateField_Name")
        expression = html.unescape(html.unescape(config_text(node, "Expression")))
        group_fields = _child_fields(node, "GroupByFields")
        match = re.fullmatch(
            rf"\[Row-1:{re.escape(output_field)}\]\s*\+\s*\[([^\]]+)\]",
            expression,
        )
        ordering = ctx.ordering
        if (
            not output_field
            or not match
            or not group_fields
            or any(not name for name in group_fields)
            or not ordering
        ):
            return None
        source, name = ctx.sources[0], ctx.name
        if ctx.notebook:
            window = (
                f"Window.partitionBy(*{json.dumps(group_fields)})."
                f"orderBy({_pyspark_order(ordering)})."
                "rowsBetween(Window.unboundedPreceding, Window.currentRow)"
            )
            statements = [
                f"{name} = {source}.withColumn("
                f"{json.dumps(output_field)}, "
                f"F.sum(F.col({json.dumps(match.group(1))}).cast('double')).over({window}))"
            ]
        else:
            grouped = ctx.unique(f"{name}_Grouped")
            grouped_columns = ", ".join(m_string(item) for item in group_fields)
            value_field = m_string(match.group(1))
            row_index = m_string("__row_index")
            rows_field = m_string("__rows")
            statements = [
                f"    {grouped} = Table.Group("
                f"{source}, {{{grouped_columns}}}, "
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
        return AlteryxEmission(statements, name, ordering=ordering)


_SUMMARY_ACTIONS = frozenset({"Sum", "Count", "Avg", "Min", "Max", "CountDistinct"})
_PYSPARK_SUMMARY = {
    "Sum": "F.sum({col}.cast('double'))",
    "Count": "F.count({col})",
    "Avg": "F.avg({col}.cast('double'))",
    "Min": "F.min({col})",
    "Max": "F.max({col})",
    "CountDistinct": "F.countDistinct({col})",
}
_M_SUMMARY = {
    "Sum": "List.Sum(List.Transform([{field}], Number.From)), type number",
    "Count": "Table.RowCount(_), type number",
    "Avg": "List.Average(List.Transform([{field}], Number.From)), type number",
    "Min": "List.Min([{field}]), type any",
    "Max": "List.Max([{field}]), type any",
    "CountDistinct": "List.Count(List.Distinct([{field}])), type number",
}


class SummarizeEmitter(_AlteryxEmitter):
    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        summary_fields = list(
            fromstring(node.configuration.get("SummarizeFields", "<SummarizeFields/>"))
        )
        groups = [
            item.get("field", "") for item in summary_fields if item.get("action") == "GroupBy"
        ]
        aggregations = [
            (item.get("action", ""), item.get("field", ""), item.get("rename", ""))
            for item in summary_fields
            if item.get("action") != "GroupBy"
        ]
        if (
            any(not name for name in groups)
            or not aggregations
            or any(
                action not in _SUMMARY_ACTIONS or not name or not rename
                for action, name, rename in aggregations
            )
        ):
            return None
        source, name = ctx.sources[0], ctx.name
        if ctx.notebook:
            values = ", ".join(
                _PYSPARK_SUMMARY[action].format(col=f"F.col({json.dumps(column)})")
                + f".alias({json.dumps(rename)})"
                for action, column, rename in aggregations
            )
            statement = (
                f"{name} = {source}.groupBy(*{json.dumps(groups)}).agg({values})"
                if groups
                else f"{name} = {source}.agg({values})"
            )
        else:
            values = ", ".join(
                "{" + f"{m_string(rename)}, each {_M_SUMMARY[action].format(field=column)}" + "}"
                for action, column, rename in aggregations
            )
            statement = (
                f"    {name} = Table.Group("
                f"{source}, "
                f"{{{', '.join(m_string(item) for item in groups)}}}, "
                f"{{{values}}})"
            )
        return AlteryxEmission([statement], name)


@dataclass(frozen=True, slots=True)
class _JoinSide:
    """One join input: its stream, key fields, and M key list."""

    source: str
    keys: list[str]
    keys_m: str


class JoinEmitter(_AlteryxEmitter):
    """Inner join plus optional unmatched-left / unmatched-right output anchors."""

    def order_inputs(self, in_edges: list[InEdge]) -> list[InEdge] | None:
        dest_anchors = [dest_anchor.casefold() for _, _, dest_anchor in in_edges]
        if not any(dest_anchors):
            return in_edges
        if sorted(dest_anchors) != ["left", "right"]:
            return None
        return [in_edges[dest_anchors.index(side)] for side in ("left", "right")]

    @staticmethod
    def _key_sets(node: GraphNode) -> list[list[str]] | None:
        join_sides = list(fromstring(node.configuration.get("JoinInfo", "<Repeated/>")))
        side_names = [info.get("connection", "").casefold() for info in join_sides]
        if any(side_names):
            if sorted(side_names) != ["left", "right"]:
                return None
            join_sides = [join_sides[side_names.index(side)] for side in ("left", "right")]
        return [[item.get("field", "") for item in info] for info in join_sides]

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 2:
            return None
        key_sets = self._key_sets(node)
        if key_sets is None:
            return None
        join_mode = config_text(node, "JoinMode").casefold()
        outgoing_anchors = {anchor.casefold() for anchor in ctx.outgoing_anchors if anchor}
        if (
            (join_mode and join_mode != "inner")
            or not outgoing_anchors.issubset({"join", "left", "right"})
            or len(key_sets) != 2
            or any(not keys or any(not key for key in keys) for keys in key_sets)
            or len(key_sets[0]) != len(key_sets[1])
        ):
            return None
        need_join = not outgoing_anchors or "join" in outgoing_anchors
        name = ctx.name
        selection_xml = node.configuration.get("SelectConfiguration")
        selection: Element | None = None
        selected_expression: str | None = None
        inner_result_name = name
        if need_join and selection_xml is not None:
            configurations = fromstring(selection_xml).findall("Configuration")
            if (
                len(configurations) == 1
                and configurations[0].get("outputConnection", "Join") == "Join"
            ):
                selection = configurations[0].find("SelectFields")
            inner_result_name = ctx.unique(f"{name}_Raw")
            if selection is not None:
                selected_expression = join_selection_expression(
                    selection, inner_result_name, ctx.target
                )
            if selected_expression is None:
                return None
        left, right = (
            _JoinSide(source, keys, ", ".join(m_string(key) for key in keys))
            for source, keys in zip(ctx.sources, key_sets, strict=True)
        )
        emission = AlteryxEmission([], name)
        primary_emitted = False
        if need_join:
            left_cols_var = self._emit_inner(
                ctx, emission, left, right, selection, inner_result_name
            )
            if selected_expression is not None:
                self._emit_selection(
                    ctx, emission, left, selection, selected_expression, left_cols_var
                )
            emission.anchors["join"] = name
            primary_emitted = True
        for side, primary, other, temp_col in (
            ("left", left, right, "__right"),
            ("right", right, left, "__left"),
        ):
            if side not in outgoing_anchors:
                continue
            if not primary_emitted:
                self._emit_anti(ctx, name, primary, other, temp_col, emission.statements)
                emission.anchors[side] = name
                primary_emitted = True
                continue
            side_name = ctx.unique(f"{name}_{side}")
            if ctx.notebook:
                self._emit_anti(ctx, side_name, primary, other, temp_col, emission.statements)
            else:
                side_steps: list[str] = []
                self._emit_anti(ctx, side_name, primary, other, temp_col, side_steps)
                emission.extra_queries.append((side_name, side_steps, side_name))
            emission.anchors[side] = side_name
        return emission

    @staticmethod
    def _explicit_right_fields(selection: Element | None) -> list[str]:
        if selection is None:
            return []
        return sorted(
            {
                item.get("field", "")
                for item in selection
                if item.get("field", "").startswith("Right_") or item.get("input") == "Right_"
            }
        )

    def _emit_inner(
        self,
        ctx: AlteryxDagContext,
        emission: AlteryxEmission,
        left: _JoinSide,
        right: _JoinSide,
        selection: Element | None,
        result: str,
    ) -> str:
        """Emit the inner join; return the notebook left-columns variable, if any."""
        explicit_right_fields = self._explicit_right_fields(selection)
        if ctx.notebook:
            if selection is not None:
                left_cols_var = ctx.unique(f"{ctx.name}_LeftCols")
                right_map_var = ctx.unique(f"{ctx.name}_RightMap")
                right_source = ctx.unique(f"{ctx.name}_Right")
                emission.statements.extend(
                    [
                        f"{left_cols_var} = set({left.source}.columns)",
                        f"{right_map_var} = {{c: ('Right_' + c if (c in {left_cols_var} "
                        f"or ('Right_' + c) in {explicit_right_fields!r}) else c) "
                        f"for c in {right.source}.columns}}",
                        f"{right_source} = {right.source}.toDF("
                        f"*[{right_map_var}[c] for c in {right.source}.columns])",
                    ]
                )
                conditions = " & ".join(
                    f"({left.source}[{json.dumps(left_key)}] == "
                    f"{right_source}[{right_map_var}[{json.dumps(right_key)}]])"
                    for left_key, right_key in zip(left.keys, right.keys, strict=True)
                )
                drops = ""
            else:
                left_cols_var = ""
                right_source = right.source
                conditions = " & ".join(
                    f"({left.source}[{json.dumps(left_key)}] == "
                    f"{right_source}[{json.dumps(right_key)}])"
                    for left_key, right_key in zip(left.keys, right.keys, strict=True)
                )
                drops = "".join(
                    f".drop({right.source}[{json.dumps(key)}])" for key in right.keys
                )
            emission.statements.append(
                f"{result} = {left.source}.join({right_source}, {conditions}, 'inner'){drops}"
            )
            return left_cols_var
        joined = ctx.unique(f"{ctx.name}_Joined")
        right_columns = ctx.unique(f"{ctx.name}_RightColumns")
        output_columns = ctx.unique(f"{ctx.name}_OutputColumns")
        explicit_m = ", ".join(m_string(item) for item in explicit_right_fields)
        emission.statements.extend(
            [
                f"    {joined} = Table.NestedJoin("
                f"{left.source}, {{{left.keys_m}}}, {right.source}, "
                f"{{{right.keys_m}}}, {m_string('__right')}, JoinKind.Inner)",
                (
                    f"    {right_columns} = Table.ColumnNames({right.source})"
                    if selection is not None
                    else f"    {right_columns} = List.RemoveItems("
                    f"Table.ColumnNames({right.source}), {{{right.keys_m}}})"
                ),
                (
                    f"    {output_columns} = List.Transform("
                    f"{right_columns}, each if List.Contains("
                    f"Table.ColumnNames({left.source}), _) or List.Contains("
                    f'{{{explicit_m}}}, "Right_" & _) then "Right_" & _ else _)'
                    if selection is not None
                    else f"    {output_columns} = List.Transform("
                    f"{right_columns}, each if List.Contains("
                    f"Table.ColumnNames({left.source}), _) then _ & "
                    f"{m_string('_Right')} else _)"
                ),
                f"    {result} = Table.ExpandTableColumn("
                f"{joined}, {m_string('__right')}, "
                f"{right_columns}, {output_columns})",
            ]
        )
        return ""

    @staticmethod
    def _emit_selection(
        ctx: AlteryxDagContext,
        emission: AlteryxEmission,
        left: _JoinSide,
        selection: Element | None,
        selected_expression: str,
        left_cols_var: str,
    ) -> None:
        name = ctx.name
        unrenamed_right_fields = (
            sorted(
                {
                    item.get("field", "")
                    for item in selection
                    if item.get("selected") == "True"
                    and item.get("input") == "Right_"
                    and item.get("field", "").startswith("Right_")
                    and not item.get("rename")
                }
            )
            if selection is not None
            else []
        )
        if not unrenamed_right_fields:
            indent = "" if ctx.notebook else "    "
            emission.statements.append(f"{indent}{name} = {selected_expression}")
            return
        selected_step = ctx.unique(f"{name}_Selected")
        if ctx.notebook:
            emission.statements.extend(
                [
                    f"{selected_step} = {selected_expression}",
                    f"{name} = {selected_step}.toDF(*["
                    f"(c[6:] if (c in {unrenamed_right_fields!r} "
                    f"and c[6:] not in {left_cols_var}) else c) "
                    f"for c in {selected_step}.columns])",
                ]
            )
            return
        unrenamed_m = ", ".join(m_string(item) for item in unrenamed_right_fields)
        restore_pairs = ctx.unique(f"{name}_RestoreRight")
        emission.statements.extend(
            [
                f"    {selected_step} = {selected_expression}",
                f"    {restore_pairs} = List.Transform("
                f"List.Select({{{unrenamed_m}}}, "
                f"each not List.Contains(Table.ColumnNames({left.source}), "
                "Text.Range(_, 6))), each {_, Text.Range(_, 6)})",
                f"    {name} = Table.RenameColumns("
                f"{selected_step}, {restore_pairs}, MissingField.Ignore)",
            ]
        )

    @staticmethod
    def _emit_anti(
        ctx: AlteryxDagContext,
        step_name: str,
        primary: _JoinSide,
        other: _JoinSide,
        temp_col: str,
        into: list[str],
    ) -> None:
        if ctx.notebook:
            condition = " & ".join(
                f"({primary.source}[{json.dumps(primary_key)}] == "
                f"{other.source}[{json.dumps(other_key)}])"
                for primary_key, other_key in zip(primary.keys, other.keys, strict=True)
            )
            into.append(
                f"{step_name} = {primary.source}.join({other.source}, {condition}, 'left_anti')"
            )
            return
        anti_joined = ctx.unique(f"{step_name}_Anti")
        into.extend(
            [
                f"    {anti_joined} = Table.NestedJoin("
                f"{primary.source}, {{{primary.keys_m}}}, {other.source}, "
                f"{{{other.keys_m}}}, {m_string(temp_col)}, JoinKind.LeftAnti)",
                f"    {step_name} = Table.RemoveColumns("
                f"{anti_joined}, {{{m_string(temp_col)}}})",
            ]
        )


class AppendFieldsEmitter(_AlteryxEmitter):
    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if not ctx.notebook or len(ctx.sources) != 2:
            return None
        statement = f"{ctx.name} = {ctx.sources[0]}.crossJoin({ctx.sources[1]})"
        return AlteryxEmission([statement], ctx.name)


class TransposeEmitter(_AlteryxEmitter):
    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if not ctx.notebook or len(ctx.sources) != 1:
            return None
        key_fields, data_fields = (
            [
                item.get("field", "")
                for item in fromstring(node.configuration.get(key, f"<{key}/>"))
                if item.get("selected") == "True"
            ]
            for key in ("KeyFields", "DataFields")
        )
        if not key_fields or not data_fields:
            return None
        statement = (
            f"{ctx.name} = {ctx.sources[0]}.unpivot("
            f"{json.dumps(key_fields)}, {json.dumps(data_fields)}, "
            '"Name", "Value")'
        )
        return AlteryxEmission([statement], ctx.name)


class UnionEmitter(_AlteryxEmitter):
    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        union_mode = config_text(node, "Mode").casefold()
        sources, name = ctx.sources, ctx.name
        if len(sources) < 2 or union_mode not in {"byname", "bypos", "byposition"}:
            return None
        if ctx.notebook:
            union_call = (
                ".unionByName({}, allowMissingColumns=True)"
                if union_mode == "byname"
                else ".union({})"
            )
            expression = sources[0] + "".join(union_call.format(source) for source in sources[1:])
            return AlteryxEmission([f"{name} = {expression}"], name)
        if union_mode == "byname":
            return AlteryxEmission([f"    {name} = Table.Combine({{{', '.join(sources)}}})"], name)
        statements: list[str] = []
        aligned = [sources[0]]
        for idx, source in enumerate(sources[1:], start=1):
            src_cols = ctx.unique(f"{name}_SrcCols{idx}")
            tgt_cols = ctx.unique(f"{name}_TgtCols{idx}")
            tmp_cols = ctx.unique(f"{name}_TmpCols{idx}")
            tmp_tbl = ctx.unique(f"{name}_TmpPos{idx}")
            aligned_step = ctx.unique(f"{name}_Pos{idx}")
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
        return AlteryxEmission(statements, name)


class CrossTabEmitter(_AlteryxEmitter):
    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        group_fields = _child_fields(node, "GroupFields")
        header_field = field_text(node, "HeaderField")
        data_field = field_text(node, "DataField")
        methods = [
            method.get("method", "")
            for method in fromstring(node.configuration.get("Methods", "<Methods/>"))
        ]
        if (
            not group_fields
            or any(not name for name in group_fields)
            or not header_field
            or not data_field
            or methods != ["Sum"]
        ):
            return None
        source, name = ctx.sources[0], ctx.name
        if ctx.notebook:
            statement = (
                f"{name} = {source}.groupBy(*{json.dumps(group_fields)})."
                f"pivot({json.dumps(header_field)})."
                f"agg(F.sum(F.col({json.dumps(data_field)}).cast('double')))"
            )
            return AlteryxEmission([statement], name)
        columns = ", ".join(m_string(item) for item in [*group_fields, header_field, data_field])
        source_step = ctx.unique(f"{name}_Source")
        statements = [
            f"    {source_step} = Table.SelectColumns({source}, {{{columns}}})",
            f"    {name} = Table.Pivot("
            f"{source_step}, "
            f"List.Distinct(Table.Column({source_step}, "
            f"{m_string(header_field)})), "
            f"{m_string(header_field)}, {m_string(data_field)}, "
            "each List.Sum(List.Transform(_, Number.From)))",
        ]
        return AlteryxEmission(statements, name)


class PassThroughEmitter(_AlteryxEmitter):
    """Tools that forward their single input unchanged (outputs, Browse, AutoField)."""

    def __init__(self, operation: str, linear_configuration: frozenset[str]) -> None:
        super().__init__(operation)
        self.linear_configuration = linear_configuration

    def emit_dag(self, ctx: AlteryxDagContext, node: GraphNode) -> AlteryxEmission | None:
        if len(ctx.sources) != 1:
            return None
        return AlteryxEmission([], ctx.sources[0], ordering=ctx.ordering)

    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        if not ctx.is_last:
            ctx.diagnostics.append("Output/Browse must be terminal")


class AutoFieldEmitter(PassThroughEmitter):
    def emit_linear(self, ctx: AlteryxLinearContext, node: GraphNode) -> None:
        ctx.statements.append("df = df")


def default_alteryx_registry() -> EmitterRegistry[AlteryxToolEmitter]:
    """Return a fresh registry with every built-in Alteryx tool emitter."""
    return EmitterRegistry[AlteryxToolEmitter](
        [
            SelectEmitter("alteryxselect"),
            AppendFieldsEmitter("appendfields"),
            DateTimeEmitter("datetime"),
            FileInputEmitter("dbfileinput"),
            FilterEmitter("filter"),
            FileInputEmitter("inputdata"),
            TextInputEmitter("textinput"),
            FormulaEmitter("formula"),
            JoinEmitter("join"),
            MultiRowFormulaEmitter("multirowformula"),
            RecordIdEmitter("recordid"),
            RegexEmitter("regex"),
            SampleEmitter("sample"),
            SelectEmitter("select"),
            SortEmitter("sort"),
            SummarizeEmitter("summarize"),
            TransposeEmitter("transpose"),
            UnionEmitter("union"),
            UniqueEmitter("unique"),
            CrossTabEmitter("crosstab"),
            AutoFieldEmitter("autofield", frozenset({"Fields"})),
            PassThroughEmitter("outputdata", _OUTPUT_FILE_KEYS),
            PassThroughEmitter("dbfileoutput", _OUTPUT_FILE_KEYS),
            PassThroughEmitter("browse", frozenset()),
        ]
    )


ALTERYX_EMITTERS = default_alteryx_registry()

__all__ = [
    "ALTERYX_EMITTERS",
    "AlteryxDagContext",
    "AlteryxEmission",
    "AlteryxLinearContext",
    "AlteryxToolEmitter",
    "default_alteryx_registry",
]
