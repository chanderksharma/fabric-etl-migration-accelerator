"""Intake hardening: folder budgets and spooled archive members."""

import hashlib
import io
import tempfile
import zipfile
from pathlib import Path

import pytest

import etl_migration_core.intake.discovery as discovery
from etl_migration_core.intake.discovery import DiscoveryService, InputRejectedError
from etl_migration_core.intake.domain import DiscoveryLimits, SkipReason

WORKFLOW = b"<AlteryxDocument yxmdVer='2023.1'><Nodes /><Connections /></AlteryxDocument>"


def test_folder_walk_enforces_aggregate_entry_budget(tmp_path: Path) -> None:
    (tmp_path / "nested").mkdir()
    for index in range(3):
        (tmp_path / "nested" / f"flow{index}.yxmd").write_bytes(WORKFLOW + bytes([index]))

    with pytest.raises(InputRejectedError) as caught:
        DiscoveryService(DiscoveryLimits(max_archive_entries=3)).discover(tmp_path)

    assert caught.value.reason is SkipReason.ARCHIVE_ENTRY_LIMIT
    assert DiscoveryService(DiscoveryLimits(max_archive_entries=4)).discover(
        tmp_path
    ).workflow_count == 3


def test_folder_walk_enforces_aggregate_byte_budget(tmp_path: Path) -> None:
    (tmp_path / "a.yxmd").write_bytes(WORKFLOW + b"a")
    (tmp_path / "b.yxmd").write_bytes(WORKFLOW + b"b")
    (tmp_path / "ignored.txt").write_bytes(b"x" * 10_000)
    single = len(WORKFLOW) + 1

    with pytest.raises(InputRejectedError) as caught:
        DiscoveryService(
            DiscoveryLimits(max_archive_uncompressed_bytes=2 * single - 1)
        ).discover(tmp_path)

    assert caught.value.reason is SkipReason.ARCHIVE_SIZE_LIMIT
    summary = DiscoveryService(
        DiscoveryLimits(max_archive_uncompressed_bytes=2 * single)
    ).discover(tmp_path)
    assert summary.workflow_count == 2


def test_archive_members_are_spooled_and_hashed_while_streaming() -> None:
    content = WORKFLOW * 50
    entry = zipfile.ZipInfo("flow.yxmd")
    entry.compress_size = len(content)
    entry.file_size = len(content)

    with DiscoveryService()._read_member(io.BytesIO(content), entry) as member:
        assert isinstance(member.file, tempfile.SpooledTemporaryFile)
        assert member.sha256 == hashlib.sha256(content).hexdigest()
        assert member.file.read() == content
    assert member.file.closed

    with pytest.raises(InputRejectedError) as caught:
        DiscoveryService(DiscoveryLimits(max_file_bytes=10))._read_member(
            io.BytesIO(content), entry
        )
    assert caught.value.reason is SkipReason.FILE_TOO_LARGE


def test_nested_packages_spill_to_disk_without_changing_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = WORKFLOW * 200
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as package:
        package.writestr("inner.yxmd", workflow)
    archive = tmp_path / "estate.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("bundle.yxzp", inner.getvalue())
        package.writestr("direct.yxmd", workflow + b" ")
    baseline = DiscoveryService().discover(archive)

    monkeypatch.setattr(discovery, "_SPOOL_MEMORY_BYTES", 16)
    service = DiscoveryService()
    summary = service.discover(archive)

    assert summary == baseline
    by_path = {item.display_path: item for item in summary.workflows}
    nested = by_path["bundle.yxzp!inner.yxmd"]
    assert nested.sha256 == hashlib.sha256(workflow).hexdigest()
    with service.staged_workflow(nested) as staged:
        assert staged.read_bytes() == workflow
