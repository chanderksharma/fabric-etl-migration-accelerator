"""Operation emitter protocol, per-node context, and registry.

An emitter turns one neutral IR operation into Power Query M steps (Dataflow Gen2) or
PySpark statements (notebook). The compiler owns graph traversal, naming, and binding
bookkeeping; an emitter only sees one node plus the :class:`EmitterContext` the compiler
builds for it, and either returns code or :class:`Unsupported`.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from etl_migration_core.contracts.ir import EtlEdge, EtlNode
from etl_target_fabric.compilers.codegen_common import unique_numbered_name


@dataclass(frozen=True, slots=True)
class Unsupported:
    """The emitter cannot translate this node; ``diagnostic`` explains why."""

    diagnostic: str


@dataclass(frozen=True, slots=True)
class DataflowSteps:
    """``let`` steps for one stream and the identifier holding its result."""

    steps: list[str]
    result: str
    binds_sql_transform: bool = False


@dataclass(frozen=True, slots=True)
class NotebookStatements:
    """PySpark statements for one node.

    ``route_outputs`` lists ``(group, variable)`` pairs for operations that split one
    input into several named outputs. ``uses_transform_binding`` records that the code
    calls ``require_transform`` for this node's binding key.
    """

    statements: list[str]
    route_outputs: tuple[tuple[str, str], ...] = ()
    uses_transform_binding: bool = False


@dataclass(frozen=True, slots=True)
class RoutePlan:
    """One output stream of an operation that splits its input (for example a router)."""

    group: str
    name: str
    aliases: tuple[tuple[str, str], ...]
    condition: str


@dataclass(slots=True)
class EmitterContext:
    """State the compiler threads through emission of one node.

    ``used_names`` is shared across the whole mapping (M step names or Python variable
    names) and is updated by :meth:`unique`. ``edge_sources`` maps an index into
    ``incoming_edges`` to the generated name of the stream feeding that edge.
    """

    name: str
    sources: list[str]
    binding_key: str
    incoming_edges: list[EtlEdge]
    by_id: Mapping[str, EtlNode]
    used_names: set[str]
    edge_sources: dict[int, str] = field(default_factory=dict)
    route: RoutePlan | None = None

    def unique(self, base: str) -> str:
        """Reserve ``base`` (or ``base_<n>``) in the shared name set."""
        return unique_numbered_name(base, self.used_names)

    @staticmethod
    def unsupported(node: EtlNode) -> Unsupported:
        return Unsupported(f"Unsupported {node.operation} configuration")


@runtime_checkable
class OperationEmitter(Protocol):
    """Translate one neutral IR operation to each compute target."""

    @property
    def operation(self) -> str: ...

    @property
    def notebook_binding_fallback(self) -> bool:
        """Whether an unsupported notebook node becomes a ``require_transform`` call.

        When False the compiler scaffolds the asset with the returned diagnostic.
        """
        ...

    def emit_dataflow(
        self, ctx: EmitterContext, node: EtlNode
    ) -> DataflowSteps | Unsupported: ...

    def emit_notebook(
        self, ctx: EmitterContext, node: EtlNode
    ) -> NotebookStatements | Unsupported: ...


@runtime_checkable
class StreamSplittingEmitter(OperationEmitter, Protocol):
    """An operation whose Dataflow output is several streams (one query per route).

    The compiler calls :meth:`plan_dataflow_routes` while building the stream graph and
    then :meth:`emit_dataflow` once per route with ``ctx.route`` set.
    """

    def plan_dataflow_routes(self, node: EtlNode, base_name: str) -> list[RoutePlan] | None: ...


class NamedEmitter(Protocol):
    """Anything a registry can key: an emitter for one named operation."""

    @property
    def operation(self) -> str: ...



class EmitterRegistry[EmitterT: NamedEmitter]:
    """Emitters keyed by operation name (neutral IR operation or Alteryx tool name)."""

    def __init__(self, emitters: Iterable[EmitterT] = ()) -> None:
        self._emitters: dict[str, EmitterT] = {}
        for emitter in emitters:
            self.register(emitter)

    def register(self, emitter: EmitterT) -> None:
        if emitter.operation in self._emitters:
            raise ValueError(f"An emitter is already registered for {emitter.operation!r}")
        self._emitters[emitter.operation] = emitter

    def get(self, operation: str) -> EmitterT | None:
        return self._emitters.get(operation)

    def operations(self) -> frozenset[str]:
        return frozenset(self._emitters)

    def __contains__(self, operation: object) -> bool:
        return operation in self._emitters

    def __iter__(self) -> Iterator[EmitterT]:
        return iter(self._emitters.values())

    def __len__(self) -> int:
        return len(self._emitters)


__all__ = [
    "DataflowSteps",
    "EmitterContext",
    "EmitterRegistry",
    "NamedEmitter",
    "NotebookStatements",
    "OperationEmitter",
    "RoutePlan",
    "StreamSplittingEmitter",
    "Unsupported",
]
