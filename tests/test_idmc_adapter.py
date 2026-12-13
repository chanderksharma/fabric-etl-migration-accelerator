"""IICS/IDMC export package adapter tests."""

import hashlib
import zipfile
from pathlib import Path
from typing import Any

import pytest

from etl_migration_core.contracts.ir import AssetType, GraphKind, SourcePlatform
from etl_migration_core.sources.informatica_idmc import IdmcSourceAdapter

FIXTURE = Path(__file__).parent / "fixtures" / "idmc" / "basic_export"


def test_idmc_adapter_parses_export_directory() -> None:
    adapter = IdmcSourceAdapter()

    match = adapter.probe(FIXTURE, "basic_export")
    assert match is not None
    package = adapter.parse(FIXTURE, match)

    assert package.source_platform is SourcePlatform.INFORMATICA_IDMC
    assert package.export_version == "3"
    assert {asset.asset_type for asset in package.assets} == {
        AssetType.MAPPING,
        AssetType.MAPPING_TASK,
        AssetType.TASKFLOW,
    }
    mapping = next(asset for asset in package.assets if asset.asset_type is AssetType.MAPPING)
    assert mapping.mapping_graphs[0].kind is GraphKind.MAPPING
    taskflow = next(asset for asset in package.assets if asset.asset_type is AssetType.TASKFLOW)
    assert taskflow.orchestration_graph is not None
    assert taskflow.orchestration_graph.kind is GraphKind.ORCHESTRATION


def test_idmc_adapter_parses_equivalent_zip_package(tmp_path: Path) -> None:
    archive = tmp_path / "idmc-export.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zip_package:
        for path in FIXTURE.rglob("*"):
            if path.is_file():
                zip_package.write(path, path.relative_to(FIXTURE).as_posix())
    adapter = IdmcSourceAdapter()

    match = adapter.probe(archive, archive.name)
    assert match is not None
    parsed = adapter.parse(archive, match)

    assert len(parsed.assets) == 3
    assert parsed.export_id == archive.name



def test_idmc_zip_reader_closes_archives_and_hashes_in_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "idmc-export.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zip_package:
        for path in FIXTURE.rglob("*"):
            if path.is_file():
                zip_package.write(path, path.relative_to(FIXTURE).as_posix())
    unsafe = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(unsafe, "w") as zip_package:
        zip_package.writestr("manifest.json", '{"assets": []}')
        zip_package.writestr("../escape.json", "{}")
    opened: list[zipfile.ZipFile] = []
    real_zipfile = zipfile.ZipFile

    def tracking_zipfile(*args: Any, **kwargs: Any) -> zipfile.ZipFile:
        handle = real_zipfile(*args, **kwargs)
        opened.append(handle)
        return handle

    monkeypatch.setattr(zipfile, "ZipFile", tracking_zipfile)
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: pytest.fail("source hash must stream instead of read_bytes"),
    )
    adapter = IdmcSourceAdapter()

    match = adapter.probe(archive, archive.name)
    assert match is not None
    package = adapter.parse(archive, match)
    assert adapter.probe(unsafe, unsafe.name) is None
    with pytest.raises(ValueError, match="escapes"):
        adapter.parse(unsafe, match)

    assert len(opened) == 4
    assert all(handle.fp is None for handle in opened)
    digest = hashlib.sha256()
    with archive.open("rb") as stream:
        digest.update(stream.read())
    assert package.source_sha256 == digest.hexdigest()
