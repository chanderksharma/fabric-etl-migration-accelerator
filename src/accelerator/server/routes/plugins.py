"""Browser session token and the plugin, source, and tool-registry catalogs."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import TypeAdapter

from accelerator.intake.uploads import BoundedUploadRoute
from accelerator.server.dependencies import app_state, plugin_host
from accelerator.server.schemas import PluginsResponse, SourcesResponse
from etl_migration_core.sources.alteryx.graph import WorkflowGraph
from etl_target_fabric.assessment.workflow import REGISTRY_VERSION, RULES_VERSION, registry_entries

router = APIRouter(route_class=BoundedUploadRoute)


@router.get("/api/session")
def browser_session() -> dict[str, str]:
    return {"token": app_state().csrf_token}


@router.get("/api/graph/schema")
def graph_schema() -> dict[str, object]:
    return TypeAdapter(WorkflowGraph).json_schema()


@router.get("/api/registry")
def tool_registry() -> dict[str, object]:
    return {
        "version": REGISTRY_VERSION,
        "rules_version": RULES_VERSION,
        "entries": registry_entries(),
    }


@router.get("/api/sources", response_model=SourcesResponse)
def list_source_adapters() -> SourcesResponse:
    """List registered built-in and plugin source adapters."""
    return SourcesResponse(sources=list(plugin_host().sources()))


@router.get("/api/plugins", response_model=PluginsResponse)
def list_plugins() -> PluginsResponse:
    """Report which installed plugins loaded, failed, or were excluded by the allowlist."""
    catalog = plugin_host().catalog()
    return PluginsResponse(
        allowlist=list(catalog.allowlist) if catalog.allowlist is not None else None,
        failed_count=catalog.failed_count,
        plugins=list(catalog.plugins),
        diagnostics=list(catalog.diagnostics),
    )
