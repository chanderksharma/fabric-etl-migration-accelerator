"""Time limits, cancellation, bounded parallelism, admission limits, and retention."""

from __future__ import annotations

import io
import os
import shutil
import sqlite3
import threading
import time
import zipfile
from collections import namedtuple
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from accelerator.runtime import limits
from accelerator.runtime.limits import QueueFullError
from accelerator.runtime.publication import build_archive, build_manifest
from accelerator.runtime.runs import RunService
from accelerator.runtime.store import STALE_STAGING_SECONDS, RunStore
from accelerator.server.api import app
from accelerator.settings import Settings
from etl_migration_core.contracts.ir import (
    EXTENSIBLE_SOURCE_IR_VERSION,
    AssetType,
    EtlAsset,
    EtlPackage,
)
from etl_migration_core.sources.base import SourceMatch
from etl_migration_core.sources.registry import SourceAdapterRegistry

SAMPLE = Path(__file__).parents[1] / "alteryx-workflows" / "sample_alteryx_workflow.yxmd"
DAY = 24 * 60 * 60
DiskUsage = namedtuple("DiskUsage", "total used free")


@dataclass(frozen=True)
class TinyAdapter:
    adapter_id: str = "tiny"
    platform: str = "tiny"
    product: str = "Tiny"
    adapter_version: str = "1.0"
    parser_version: str = "1.0"
    registry_version: str = "1.0"
    rules_version: str = "1.0"
    supported_extensions: tuple[str, ...] = (".tny",)

    def probe(self, path: Path, display_path: str) -> SourceMatch | None:
        if not path.read_bytes().startswith(b"tiny"):
            return None
        return SourceMatch(
            adapter_id=self.adapter_id,
            platform=self.platform,
            product=self.product,
            asset_type="workflow",
            confidence=100,
            display_path=display_path,
        )

    def parse(self, path: Path, match: SourceMatch) -> EtlPackage:
        name = Path(match.display_path).stem
        return EtlPackage(
            ir_version=EXTENSIBLE_SOURCE_IR_VERSION,
            source_platform=self.platform,
            source_product=self.product,
            export_id=match.display_path,
            assets=(EtlAsset(native_id=name, name=name, asset_type=AssetType.WORKFLOW),),
        )


def _service(
    tmp_path: Path,
    *,
    item_timeout_seconds: float = 120,
    run_timeout_seconds: float = 3600,
    max_parallel_items: int = 4,
) -> RunService:
    return RunService(
        tmp_path / "state",
        source_registry=SourceAdapterRegistry((TinyAdapter(),)),
        item_timeout_seconds=item_timeout_seconds,
        run_timeout_seconds=run_timeout_seconds,
        max_parallel_items=max_parallel_items,
    )


def _snapshot(service: RunService, tmp_path: Path, *names: str) -> str:
    folder = tmp_path / "input"
    folder.mkdir()
    for name in names:
        (folder / f"{name}.tny").write_bytes(b"tiny " + name.encode())
    return service.preview(folder).snapshot_id


def _hang_items(
    service: RunService, monkeypatch: pytest.MonkeyPatch, release: threading.Event, *names: str
) -> None:
    original = service._assessments.assess_item_with_neutral

    def assess(item):  # type: ignore[no-untyped-def]
        if any(item.display_path.startswith(name) for name in names):
            release.wait(30)
        return original(item)

    monkeypatch.setattr(service._assessments, "assess_item_with_neutral", assess)


@pytest.fixture
def release() -> Iterator[threading.Event]:
    event = threading.Event()
    yield event
    event.set()


def test_item_over_its_time_limit_fails_alone_and_the_run_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: threading.Event
) -> None:
    with _service(tmp_path, item_timeout_seconds=0.3) as service:
        run = service.create_run(_snapshot(service, tmp_path, "good", "hung"))
        _hang_items(service, monkeypatch, release, "hung")

        started = time.monotonic()
        service.execute(run.id)

        assert time.monotonic() - started < 10
        finished = service.get_run(run.id)
        assert finished.status == "completed"
        assert finished.processed == 2
        assert finished.result is not None
        assert [item.path for item in finished.result.assessments] == ["good.tny!good"]
        assert finished.result.failures == [
            "hung.tny: timed out after 0.3 seconds (ACCELERATOR_ITEM_TIMEOUT_SECONDS)"
        ]


def test_run_over_its_time_limit_fails_without_waiting_for_hung_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: threading.Event
) -> None:
    with _service(tmp_path, run_timeout_seconds=0.3, item_timeout_seconds=0) as service:
        run = service.create_run(_snapshot(service, tmp_path, "hung"))
        _hang_items(service, monkeypatch, release, "hung")

        started = time.monotonic()
        service.execute(run.id)

        assert time.monotonic() - started < 10
        failed = service.get_run(run.id)
        assert failed.status == "failed"
        assert "0.3-second time limit" in (failed.error or "")
        with service._connection() as connection:
            assert connection.execute(
                "SELECT lease FROM runs WHERE id=?", (run.id,)
            ).fetchone()["lease"] == 0


def test_cancel_stops_a_run_that_is_waiting_on_a_hung_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: threading.Event
) -> None:
    monkeypatch.setattr("accelerator.runtime.run_queue.WORKER_POLL_SECONDS", 0.05)
    with _service(tmp_path, item_timeout_seconds=0) as service:
        run = service.create_run(_snapshot(service, tmp_path, "hung"))
        _hang_items(service, monkeypatch, release, "hung")
        worker = threading.Thread(target=service.execute, args=(run.id,))
        worker.start()
        deadline = time.monotonic() + 10
        while service.get_run_status(run.id).status != "running":
            assert time.monotonic() < deadline
            time.sleep(0.02)

        service.cancel(run.id)
        worker.join(timeout=10)

        assert not worker.is_alive(), "execute kept waiting for the hung item"
        assert service.get_run_status(run.id).status == "cancelled"


def test_items_share_one_bounded_pool_across_concurrent_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = threading.Lock()
    active = 0
    peak = 0
    with _service(tmp_path, max_parallel_items=2) as service:
        snapshot = _snapshot(service, tmp_path, *(f"wf{index}" for index in range(6)))
        runs = [service.create_run(snapshot) for _ in range(2)]
        original = service._assessments.assess_item_with_neutral

        def assess(item):  # type: ignore[no-untyped-def]
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return original(item)

        monkeypatch.setattr(service._assessments, "assess_item_with_neutral", assess)
        workers = [threading.Thread(target=service.execute, args=(run.id,)) for run in runs]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30)

        assert [service.get_run_status(run.id).status for run in runs] == ["completed"] * 2
    assert peak == 2


def test_generation_jobs_are_deduplicated_and_cancellable(tmp_path: Path) -> None:
    with RunService(tmp_path / "state") as service:
        run = service.create_run(service.preview(SAMPLE).snapshot_id)
        service.execute(run.id)

        first = service.create_generation_job(run.id, "notebook")
        assert service.create_generation_job(run.id, "notebook").id == first.id
        other = service.create_generation_job(run.id, "dataflow")
        assert other.id != first.id

        cancelled = service.cancel_generation_job(run.id, first.id)
        assert cancelled.status == "cancelled"
        service.execute_generation_job(first.id)
        assert service.cancel_generation_job(run.id, first.id).status == "cancelled"
        assert first.id not in service.pending_generation_jobs()
        assert service.create_generation_job(run.id, "notebook").id != first.id
        with pytest.raises(KeyError):
            service.cancel_generation_job(run.id, "0" * 32)
        with pytest.raises(sqlite3.IntegrityError), service._connection() as connection:
            connection.execute(
                """INSERT INTO generation_jobs (id, run_id, target, status, created_at)
                VALUES ('dup', ?, 'dataflow', 'queued', 0)""",
                (run.id,),
            )


def test_migration_cancels_duplicate_active_jobs_before_indexing(tmp_path: Path) -> None:
    state = tmp_path / "state"
    RunStore(state).close()
    with sqlite3.connect(state / "runs.db") as connection:
        connection.execute("DROP INDEX generation_jobs_active")
        connection.executemany(
            """INSERT INTO generation_jobs (id, run_id, target, status, created_at)
            VALUES (?, 'run', 'notebook', 'queued', ?)""",
            [("old", 1.0), ("new", 2.0)],
        )
        connection.execute("PRAGMA user_version=12")
    connection.close()

    store = RunStore(state)
    with store.connection() as migrated:
        statuses = dict(migrated.execute("SELECT id, status FROM generation_jobs").fetchall())
    store.close()

    assert statuses == {"old": "queued", "new": "cancelled"}


def test_queue_cap_refuses_new_runs_and_jobs_with_429(tmp_path: Path) -> None:
    with RunService(tmp_path / "state", max_queued=1) as service:
        snapshot = service.preview(SAMPLE).snapshot_id
        done = service.create_run(snapshot)
        service.execute(done.id)
        service.create_run(snapshot)
        with pytest.raises(QueueFullError):
            service.create_run(snapshot)
        with pytest.raises(QueueFullError):
            service.create_generation_job(done.id, "notebook")

        previous = getattr(app.state, "run_service", None)
        app.state.run_service = service
        try:
            client = TestClient(
                app,
                base_url="http://localhost",
                headers={"x-accelerator-token": app.state.csrf_token},
            )
            refused = client.post("/api/runs", json={"snapshot_id": snapshot})
            refused_job = client.post(f"/api/runs/{done.id}/jobs")
        finally:
            app.state.run_service = previous
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "30"
    assert refused_job.status_code == 429


def test_api_cancels_generation_jobs_and_runs_without_loading_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with RunService(tmp_path / "state") as service:
        run = service.create_run(service.preview(SAMPLE).snapshot_id)
        service.execute(run.id)
        job = service.create_generation_job(run.id, "notebook")
        monkeypatch.setattr(app.state, "run_service", service, raising=False)
        client = TestClient(
            app,
            base_url="http://localhost",
            headers={"x-accelerator-token": app.state.csrf_token},
        )

        cancelled = client.post(f"/api/runs/{run.id}/jobs/{job.id}/cancel")
        missing = client.post(f"/api/runs/{run.id}/jobs/{'0' * 32}/cancel")
        run_cancel = client.post(f"/api/runs/{run.id}/cancel")
        unknown_run = client.post(f"/api/runs/{'0' * 32}/cancel")

    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert missing.status_code == 404
    assert run_cancel.status_code == 200
    assert run_cancel.json()["status"] == "completed"
    assert run_cancel.json()["result"] is None
    assert unknown_run.status_code == 404


def test_low_disk_space_refuses_staging_preview_and_publish_with_507(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with RunService(tmp_path / "state") as service:
        run = service.create_run(service.preview(SAMPLE).snapshot_id)
        service.execute(run.id)
        monkeypatch.setattr(app.state, "run_service", service, raising=False)
        monkeypatch.setattr(
            shutil, "disk_usage", lambda _path: DiskUsage(10**12, 10**12 - 1024, 1024)
        )
        client = TestClient(
            app,
            base_url="http://localhost",
            headers={"x-accelerator-token": app.state.csrf_token},
        )

        local = client.post("/api/snapshots/local", json={"path": str(SAMPLE)})
        upload = client.post(
            "/api/snapshots/upload",
            data={"mode": "files"},
            files=[("files", ("a.yxmd", SAMPLE.read_bytes(), "application/xml"))],
        )
        publish = client.post(f"/api/runs/{run.id}/publications")

    assert [local.status_code, upload.status_code, publish.status_code] == [507, 507, 507]
    assert "free disk space" in local.json()["detail"]


def test_free_space_floor_of_zero_disables_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _path: DiskUsage(10**12, 10**12 - 1024, 1024)
    )
    limits.ensure_free_space(tmp_path, 0, operation="test")
    with pytest.raises(limits.InsufficientStorageError):
        limits.ensure_free_space(tmp_path / "missing" / "child", 4096, operation="test")


def test_garbage_collection_removes_only_stale_staging_dirs(tmp_path: Path) -> None:
    state = tmp_path / "state"
    store = RunStore(state)
    stale = [state / "candidate-preview-abc", state / "publications" / "r" / ".staging-x"]
    fresh = state / "deployment-plan-new"
    unrelated = state / "snapshots" / "keep"
    for path in (*stale, fresh, unrelated):
        path.mkdir(parents=True)
        (path / "file.txt").write_text("12345", encoding="utf-8")
    old = time.time() - STALE_STAGING_SECONDS - 60
    for path in stale:
        os.utime(path, (old, old))
    os.utime(unrelated, (old, old))

    planned = store.collect_garbage(max_age_days=30, max_cache_bytes=10**9, dry_run=True)
    applied = store.collect_garbage(max_age_days=30, max_cache_bytes=10**9)
    store.close()

    assert planned.staging_dirs_deleted == applied.staging_dirs_deleted == 2
    assert applied.bytes_freed == 10
    assert not any(path.exists() for path in stale)
    assert fresh.is_dir()
    assert unrelated.is_dir()


def _old_completed_run(service: RunService) -> None:
    with service._connection() as connection:
        connection.execute(
            """INSERT INTO runs (id, snapshot, status, total, created_at)
            VALUES ('expired', 'gone', 'completed', 0, ?)""",
            (time.time() - 90 * DAY,),
        )


def _run_ids(service: RunService) -> set[str]:
    with service._connection() as connection:
        return {row["id"] for row in connection.execute("SELECT id FROM runs")}


@pytest.mark.parametrize(("interval", "expected"), [("24", set()), ("0", {"expired"})])
def test_server_startup_applies_retention_unless_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interval: str, expected: set[str]
) -> None:
    monkeypatch.setenv("ACCELERATOR_GC_INTERVAL_HOURS", interval)
    service = RunService(tmp_path / "state")
    _old_completed_run(service)
    monkeypatch.setattr(app.state, "run_service", service, raising=False)
    with TestClient(app, base_url="http://localhost"):
        deadline = time.monotonic() + 10
        while _run_ids(service) != expected and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _run_ids(service) == expected


def test_streamed_publication_package_matches_the_in_memory_archive(tmp_path: Path) -> None:
    with RunService(tmp_path / "state") as service:
        run = service.create_run(service.preview(SAMPLE).snapshot_id)
        service.execute(run.id)
        publication = service.publish_artifacts(run.id)

        with service.open_publication_package(run.id, publication.digest) as package:
            streamed = package.read()

        expected = build_archive(publication.root, build_manifest(publication.root, run.id))
    assert streamed == expected
    with zipfile.ZipFile(io.BytesIO(streamed)) as archive:
        assert "publication-manifest.json" in archive.namelist()


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("ACCELERATOR_ITEM_TIMEOUT_SECONDS", "-1", "greater than or equal to 0"),
        ("ACCELERATOR_RUN_TIMEOUT_SECONDS", "soon", "must be a number"),
        ("ACCELERATOR_MAX_QUEUED", "0", "between 1 and"),
        ("ACCELERATOR_MAX_PARALLEL_ITEMS", "65", "between 1 and 64"),
        ("ACCELERATOR_METRICS", "maybe", "Invalid boolean"),
    ],
)
def test_invalid_limit_settings_are_rejected(name: str, value: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Settings.from_environment({name: value})


def test_limit_settings_flow_into_the_run_service(tmp_path: Path) -> None:
    settings = Settings.from_environment(
        {
            "ACCELERATOR_STATE_DIR": str(tmp_path / "state"),
            "ACCELERATOR_ITEM_TIMEOUT_SECONDS": "5",
            "ACCELERATOR_RUN_TIMEOUT_SECONDS": "60",
            "ACCELERATOR_MAX_QUEUED": "7",
            "ACCELERATOR_MAX_PARALLEL_ITEMS": "3",
            "ACCELERATOR_MIN_FREE_BYTES": "0",
        }
    )
    with RunService.from_settings(settings) as service:
        configured = (
            service.item_timeout_seconds,
            service.run_timeout_seconds,
            service.max_queued,
            service._items.size,
            service.min_free_bytes,
        )
    assert configured == (5.0, 60.0, 7, 3, 0)
