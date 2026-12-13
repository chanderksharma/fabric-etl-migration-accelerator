"""Per-operation code emitters for the Fabric compilers.

``IR_EMITTERS`` is the registry the neutral-IR compiler (``compilers/ir.py``) uses. Add an
operation by implementing :class:`OperationEmitter` and registering it; the compiler
scaffolds Dataflow output for any operation without an emitter and compiles notebook
nodes without one to a ``require_transform`` binding that fails until configured.
"""

from etl_target_fabric.compilers.emitters.base import (
    DataflowSteps,
    EmitterContext,
    EmitterRegistry,
    NotebookStatements,
    OperationEmitter,
    RoutePlan,
    StreamSplittingEmitter,
    Unsupported,
)
from etl_target_fabric.compilers.emitters.ir_operations import IR_EMITTERS, default_ir_registry

__all__ = [
    "IR_EMITTERS",
    "DataflowSteps",
    "EmitterContext",
    "EmitterRegistry",
    "NotebookStatements",
    "OperationEmitter",
    "RoutePlan",
    "StreamSplittingEmitter",
    "Unsupported",
    "default_ir_registry",
]
