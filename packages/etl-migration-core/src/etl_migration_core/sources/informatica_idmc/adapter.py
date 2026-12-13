"""Bounded parser for IICS/IDMC export packages."""

from __future__ import annotations

import hashlib
import json
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol

from pydantic import JsonValue

from etl_migration_core.contracts.ir import (
    AssetType,
    EtlAsset,
    EtlDependency,
    EtlEdge,
    EtlGraph,
    EtlNode,
    EtlPackage,
    EtlPort,
    GraphKind,
    NodeKind,
    SourceLocation,
    SourcePlatform,
)
from etl_migration_core.io.archive import (
    hash_directory,
    validate_archive_entries,
)
from etl_migration_core.io.limits import DiscoveryLimits
from etl_migration_core.sources.base import SourceMatch

MAX_ENTRIES = 10_000
MAX_EXPANDED_BYTES = 2 * 1024 * 1024 * 1024
MAX_JSON_BYTES = 10 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100.0
_HASH_CHUNK_BYTES = 1024 * 1024


class IdmcSourceAdapter:
    """Parse offline IDMC export packages into canonical ETL IR."""

    adapter_id = "informatica-idmc"
    platform = SourcePlatform.INFORMATICA_IDMC
    product = "Informatica IDMC"
    adapter_version = "1.0.0"
    parser_version = "1.0.0"
    registry_version = "2026.11.1"
    rules_version = "1.0.0"

    def matches_directory(self, root: Path) -> bool:
        """Recognize an extracted IDMC export folder."""
        return (root / "manifest.json").is_file() and (root / "Explore").is_dir()

    def probe(self, path: Path, display_path: str) -> SourceMatch | None:
        """Recognize an extracted or zipped IDMC export package."""
        try:
            with _open_reader(path) as reader:
                manifest = reader.json("manifest.json")
        except (OSError, ValueError, KeyError, json.JSONDecodeError, zipfile.BadZipFile):
            return None
        if not isinstance(manifest.get("assets"), list):
            return None
        return SourceMatch(
            adapter_id=self.adapter_id,
            platform=self.platform,
            product=self.product,
            asset_type="export_package",
            confidence=100,
            display_path=display_path,
        )

    def parse(self, path: Path, match: SourceMatch) -> EtlPackage:
        """Parse supported mappings, mapping tasks, and taskflows."""
        assets: list[EtlAsset] = []
        with _open_reader(path) as reader:
            manifest = reader.json("manifest.json")
            for entry in _object_list(manifest.get("assets")):
                asset_path = str(entry.get("path", "")).strip("/")
                metadata = reader.json(f"{asset_path}/metadata.json")
                asset_data = reader.optional_json(f"{asset_path}/asset.json")
                assets.append(
                    _asset(
                        metadata,
                        asset_data,
                        match.display_path,
                        asset_path,
                    )
                )
        return EtlPackage(
            source_platform=self.platform,
            source_product=self.product,
            export_id=path.name,
            export_version=_string(manifest.get("exportVersion")),
            source_sha256=_source_hash(path),
            assets=tuple(assets),
            metadata={"organization": manifest.get("organization")},
        )


class _Reader(Protocol):
    def json(self, name: str) -> dict[str, JsonValue]:
        """Read one required JSON object."""

    def optional_json(self, name: str) -> dict[str, JsonValue]:
        """Read one optional JSON object."""


class _DirectoryReader:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def json(self, name: str) -> dict[str, JsonValue]:
        path = (self.root / Path(*PurePosixPath(name).parts)).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            raise KeyError(name)
        if path.stat().st_size > MAX_JSON_BYTES:
            raise ValueError("IDMC JSON asset exceeds the size limit")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("IDMC JSON asset must be an object")
        return value

    def optional_json(self, name: str) -> dict[str, JsonValue]:
        try:
            return self.json(name)
        except KeyError:
            return {}


class _ZipReader:
    """Validated IDMC ZIP reader; always use as a context manager so the archive closes."""

    def __init__(self, path: Path) -> None:
        self.archive = zipfile.ZipFile(path)
        try:
            self.names = _validated_names(path, self.archive.infolist())
        except BaseException:
            self.archive.close()
            raise

    def close(self) -> None:
        self.archive.close()

    def json(self, name: str) -> dict[str, JsonValue]:
        normalized = PurePosixPath(name).as_posix()
        if normalized not in self.names:
            raise KeyError(name)
        value = json.loads(self.archive.read(normalized).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("IDMC JSON asset must be an object")
        return value

    def optional_json(self, name: str) -> dict[str, JsonValue]:
        try:
            return self.json(name)
        except KeyError:
            return {}


def _validated_names(path: Path, entries: list[zipfile.ZipInfo]) -> set[str]:
    validate_archive_entries(
        path,
        entries,
        DiscoveryLimits(
            max_file_bytes=MAX_JSON_BYTES,
            max_archive_entries=MAX_ENTRIES,
            max_archive_uncompressed_bytes=MAX_EXPANDED_BYTES,
            max_compression_ratio=MAX_COMPRESSION_RATIO,
        ),
    )
    names: set[str] = set()
    for entry in entries:
        if entry.file_size > MAX_JSON_BYTES and entry.filename.endswith(".json"):
            raise ValueError("IDMC JSON asset exceeds the size limit")
        if entry.compress_size == 0 and entry.file_size:
            raise ValueError("IDMC package contains an invalid compressed entry")
        names.add(entry.filename.rstrip("/"))
    return names


@contextmanager
def _open_reader(path: Path) -> Iterator[_Reader]:
    if path.is_dir():
        yield _DirectoryReader(path)
        return
    if path.is_file() and zipfile.is_zipfile(path):
        reader = _ZipReader(path)
        try:
            yield reader
        finally:
            reader.close()
        return
    raise ValueError("IDMC source must be an export directory or ZIP package")


def _asset(
    metadata: dict[str, JsonValue],
    content: dict[str, JsonValue],
    display_path: str,
    asset_path: str,
) -> EtlAsset:
    native_type = _string(metadata.get("type")) or "UNKNOWN"
    asset_type = {
        "DTEMPLATE": AssetType.MAPPING,
        "MTT": AssetType.MAPPING_TASK,
        "TASKFLOW": AssetType.TASKFLOW,
    }.get(native_type, AssetType.UNKNOWN)
    native_id = _string(metadata.get("id")) or asset_path
    name = _string(metadata.get("name")) or Path(asset_path).stem
    mapping_graphs: tuple[EtlGraph, ...] = ()
    orchestration_graph: EtlGraph | None = None
    dependencies: tuple[EtlDependency, ...] = ()
    if asset_type is AssetType.MAPPING:
        mapping_graphs = (_mapping_graph(content, display_path, asset_path),)
    elif asset_type is AssetType.TASKFLOW:
        orchestration_graph = _taskflow_graph(content, display_path, asset_path)
    elif asset_type is AssetType.MAPPING_TASK:
        mapping_id = _string(metadata.get("mappingId"))
        if mapping_id:
            dependencies = (
                EtlDependency(
                    source_native_id=native_id,
                    target_native_id=mapping_id,
                    kind="mapping_task_mapping",
                ),
            )
    return EtlAsset(
        native_id=native_id,
        name=name,
        asset_type=asset_type,
        folder=_string(metadata.get("path")),
        mapping_graphs=mapping_graphs,
        orchestration_graph=orchestration_graph,
        dependencies=dependencies,
        source_location=SourceLocation(path=display_path, object_path=asset_path),
        metadata={"native_type": native_type},
    )


def _mapping_graph(
    content: dict[str, JsonValue],
    display_path: str,
    asset_path: str,
) -> EtlGraph:
    nodes = tuple(
        _idmc_node(value, display_path, asset_path)
        for value in _object_list(content.get("transformations"))
    )
    edges = tuple(
        EtlEdge(
            source=_string(value.get("from")),
            target=_string(value.get("to")),
            source_port=_string(value.get("fromField")) or _string(value.get("sourcePort")) or None,
            target_port=_string(value.get("toField")) or _string(value.get("targetPort")) or None,
        )
        for value in _object_list(content.get("links"))
    )
    return EtlGraph(kind=GraphKind.MAPPING, nodes=nodes, edges=edges)


def _taskflow_graph(
    content: dict[str, JsonValue],
    display_path: str,
    asset_path: str,
) -> EtlGraph:
    nodes = tuple(
        EtlNode(
            native_id=_string(value.get("id")),
            name=_string(value.get("name")),
            operation=_string(value.get("type")).casefold().replace(" ", "_"),
            kind=(
                NodeKind.CONTROL
                if _string(value.get("type")).casefold() in {"start", "decision", "end"}
                else NodeKind.TASK
            ),
            native_type=_string(value.get("type")),
            properties={
                key: item
                for key, item in value.items()
                if key not in {"id", "name", "type"}
            },
            source_location=SourceLocation(
                path=display_path,
                object_path=f"{asset_path}/{_string(value.get('id'))}",
            ),
        )
        for value in _object_list(content.get("steps"))
    )
    edges = tuple(
        EtlEdge(
            source=_string(value.get("from")),
            target=_string(value.get("to")),
            condition=_string(value.get("condition")) or None,
        )
        for value in _object_list(content.get("links"))
    )
    return EtlGraph(kind=GraphKind.ORCHESTRATION, nodes=nodes, edges=edges)


def _idmc_port_direction(
    raw: str,
) -> Literal["input", "output", "input_output"]:
    upper = raw.strip().upper()
    if upper == "INPUT":
        return "input"
    if upper in {"OUTPUT", "LOCAL VARIABLE", "VARIABLE"}:
        return "output"
    return "input_output"


def _idmc_node(
    value: dict[str, JsonValue],
    display_path: str,
    asset_path: str,
) -> EtlNode:
    native_type = _string(value.get("type"))
    normalized = native_type.casefold().replace(" ", "_")
    if normalized == "source":
        kind = NodeKind.SOURCE
    elif normalized == "target":
        kind = NodeKind.TARGET
    else:
        kind = NodeKind.TRANSFORMATION
    identity = _string(value.get("id"))
    properties: dict[str, JsonValue] = {
        key: item
        for key, item in value.items()
        if key not in {"id", "name", "type"}
    }
    raw_fields = (
        _object_list(value.get("ports"))
        or _object_list(value.get("fields"))
        or _object_list(value.get("expressions"))
    )
    ports: list[EtlPort] = []
    expression_types: dict[str, JsonValue] = {}
    port_groups: dict[str, JsonValue] = {}
    port_ref_fields: dict[str, JsonValue] = {}
    master_ports: list[JsonValue] = []
    local_variable_ports: list[JsonValue] = []
    for field in raw_fields:
        field_name = _string(field.get("name"))
        if not field_name:
            continue
        raw_dir = _string(field.get("direction")) or _string(field.get("portType"))
        expr = _string(field.get("expression")) or None
        if not raw_dir:
            raw_dir = "OUTPUT" if expr else "INPUT/OUTPUT"
        direction = _idmc_port_direction(raw_dir)
        ports.append(
            EtlPort(
                name=field_name,
                direction=direction,
                data_type=_string(field.get("dataType")) or _string(field.get("type")) or None,
                expression=expr,
            )
        )
        expr_type = _string(field.get("expressionType"))
        if field.get("groupBy") is True and not expr_type:
            expr_type = "GROUPBY"
        if expr_type:
            expression_types[field_name] = expr_type
        group_name = _string(field.get("group"))
        if group_name:
            port_groups[field_name] = group_name
        ref_field = _string(field.get("refField")) or _string(field.get("ref_field"))
        if ref_field:
            port_ref_fields[field_name] = ref_field
        if field.get("master") is True or "MASTER" in raw_dir.upper():
            master_ports.append(field_name)
        if raw_dir.strip().upper() in {"LOCAL VARIABLE", "VARIABLE"}:
            local_variable_ports.append(field_name)
    if expression_types:
        properties["port_expression_types"] = expression_types
    if port_groups:
        properties["port_groups"] = port_groups
    if port_ref_fields:
        properties["port_ref_fields"] = port_ref_fields
    if master_ports:
        properties["master_ports"] = master_ports
    if local_variable_ports:
        properties["local_variable_ports"] = local_variable_ports
    raw_groups = _object_list(value.get("routerGroups")) or _object_list(value.get("groups"))
    if raw_groups:
        properties["router_groups"] = [
            {
                "name": _string(group.get("name")),
                "type": _string(group.get("type")) or "OUTPUT",
                "expression": _string(group.get("expression")) or _string(group.get("condition")),
            }
            for group in raw_groups
            if _string(group.get("name"))
        ]
    if "joinCondition" in value and "Join Condition" not in properties:
        properties["Join Condition"] = value["joinCondition"]
    if "joinType" in value and "Join Type" not in properties:
        properties["Join Type"] = value["joinType"]
    if "sourceFilter" in value and "Source Filter" not in properties:
        properties["Source Filter"] = value["sourceFilter"]
    if "sqlQuery" in value and "Sql Query" not in properties:
        properties["Sql Query"] = value["sqlQuery"]
    if "selectDistinct" in value and "Select Distinct" not in properties:
        properties["Select Distinct"] = (
            "YES" if value["selectDistinct"] in (True, "YES", "yes") else "NO"
        )
    return EtlNode(
        native_id=identity,
        name=_string(value.get("name")) or identity,
        operation=normalized or "unknown",
        kind=kind,
        native_type=native_type or None,
        ports=tuple(ports),
        properties=properties,
        source_location=SourceLocation(
            path=display_path,
            object_path=f"{asset_path}/{identity}",
        ),
    )


def _source_hash(path: Path) -> str:
    if path.is_file():
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(_HASH_CHUNK_BYTES):
                digest.update(chunk)
        return digest.hexdigest()
    return hash_directory(path)[0]


def _string(value: JsonValue) -> str:
    return value if isinstance(value, str) else ""


def _object_list(value: JsonValue) -> tuple[dict[str, JsonValue], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, dict))
