"""Object-store contract, shared snapshots and publications, and object retention.

The contract suite runs against the local-directory store, the Azure Blob store over an
in-process fake container (the subset of the Azure SDK the store calls), and, when
``ACCELERATOR_TEST_BLOB_CONNECTION_STRING`` is set (CI ``scale-out-backends`` job), a real
Azurite or Azure Storage account.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from accelerator.runtime.objects import (
    LocalObjectStore,
    ObjectCache,
    ObjectIntegrityError,
    ObjectNotFoundError,
    ObjectStore,
    object_store_from_settings,
    validate_key,
)
from accelerator.runtime.objects.azure_blob import AzureBlobObjectStore
from accelerator.runtime.objects.gc import sweep_objects
from accelerator.runtime.publication import MANIFEST_NAME
from accelerator.runtime.runs import RunService
from accelerator.settings import Settings

REPO = Path(__file__).parents[1]
ALTERYX = REPO / "alteryx-workflows"
POWERCENTER = REPO / "tests" / "fixtures" / "powercenter"
IDMC = REPO / "tests" / "fixtures" / "idmc" / "basic_export"
BLOB_CONNECTION_STRING = os.environ.get("ACCELERATOR_TEST_BLOB_CONNECTION_STRING")


# --- In-process fake of the Azure SDK container/blob clients -----------------------------


class FakeHttpError(Exception):
    """Carries ``status_code`` like ``azure.core.exceptions.HttpResponseError``."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


@dataclass
class FakeBlobProperties:
    name: str
    size: int
    metadata: dict[str, str] | None
    last_modified: datetime | None


@dataclass
class FakeRecord:
    data: bytes
    metadata: dict[str, str]
    last_modified: datetime
    options: dict[str, Any] = field(default_factory=dict)


class FakeDownloader:
    def __init__(self, name: str, record: FakeRecord) -> None:
        self._record = record
        self.properties = FakeBlobProperties(
            name, len(record.data), dict(record.metadata), record.last_modified
        )

    def chunks(self) -> Iterator[bytes]:
        data = self._record.data
        for start in range(0, len(data), 256 * 1024):
            yield data[start : start + 256 * 1024]


class FakeBlob:
    def __init__(self, container: FakeContainer, name: str) -> None:
        self._container = container
        self._name = name

    def _require_container(self) -> None:
        if not self._container.created:
            raise FakeHttpError(404)

    def upload_blob(self, data: Any, **kwargs: Any) -> object:
        self._require_container()
        if not kwargs.get("overwrite") and self._name in self._container.blobs:
            raise FakeHttpError(409)
        self._container.streamed.append(not isinstance(data, bytes | bytearray))
        content = data if isinstance(data, bytes | bytearray) else data.read()
        self._container.blobs[self._name] = FakeRecord(
            bytes(content), dict(kwargs.get("metadata") or {}), datetime.now(UTC), kwargs
        )
        return {}

    def download_blob(self, **_kwargs: Any) -> FakeDownloader:
        self._require_container()
        record = self._container.blobs.get(self._name)
        if record is None:
            raise FakeHttpError(404)
        return FakeDownloader(self._name, record)

    def exists(self, **_kwargs: Any) -> bool:
        return self._container.created and self._name in self._container.blobs

    def delete_blob(self, **_kwargs: Any) -> None:
        self._require_container()
        if self._container.blobs.pop(self._name, None) is None:
            raise FakeHttpError(404)

    def get_blob_properties(self, **_kwargs: Any) -> FakeBlobProperties:
        return self.download_blob().properties


class FakeContainer:
    def __init__(self) -> None:
        self.created = False
        self.blobs: dict[str, FakeRecord] = {}
        self.streamed: list[bool] = []

    def get_blob_client(self, blob: str) -> FakeBlob:
        return FakeBlob(self, blob)

    def list_blobs(self, **kwargs: Any) -> Iterator[FakeBlobProperties]:
        if not self.created:
            raise FakeHttpError(404)
        prefix = kwargs.get("name_starts_with") or ""
        for name in sorted(self.blobs):
            if name.startswith(prefix):
                record = self.blobs[name]
                yield FakeBlobProperties(
                    name, len(record.data), dict(record.metadata), record.last_modified
                )

    def exists(self, **_kwargs: Any) -> bool:
        return self.created

    def create_container(self, **_kwargs: Any) -> object:
        if self.created:
            raise FakeHttpError(409)
        self.created = True
        return {}


def _content_settings(**kwargs: Any) -> dict[str, Any]:
    return kwargs


def fake_blob_store(container: FakeContainer | None = None) -> AzureBlobObjectStore:
    return AzureBlobObjectStore(
        container or FakeContainer(),
        description="fake://accelerator",
        content_settings=_content_settings,
    )


# --- Store fixtures ------------------------------------------------------------------------


def _azurite_store() -> Iterator[ObjectStore]:
    container = f"test-{uuid.uuid4().hex[:20]}"
    settings = replace(
        Settings(),
        object_backend="azure-blob",
        blob_connection_string=BLOB_CONNECTION_STRING,
        blob_container=container,
    )
    store = object_store_from_settings(settings)
    assert store is not None
    yield store
    from azure.storage.blob import BlobServiceClient

    assert BLOB_CONNECTION_STRING is not None
    service = BlobServiceClient.from_connection_string(BLOB_CONNECTION_STRING)
    service.delete_container(container)


STORE_KINDS = ["local", "fake-blob", "azurite"]


@pytest.fixture(params=STORE_KINDS)
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[ObjectStore]:
    kind = request.param
    if kind == "local":
        yield LocalObjectStore(tmp_path / "objects")
    elif kind == "fake-blob":
        yield fake_blob_store()
    else:
        if not BLOB_CONNECTION_STRING:
            pytest.skip("ACCELERATOR_TEST_BLOB_CONNECTION_STRING is not set")
        yield from _azurite_store()


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- Contract ------------------------------------------------------------------------------


def test_file_round_trip_verifies_the_digest(store: ObjectStore, tmp_path: Path) -> None:
    data = os.urandom(3 * 1024 * 1024 + 17)
    source = _write(tmp_path / "in.bin", data)

    stored = store.put_file("snapshots/a/0.yxmd", source, sha256=_sha(data))
    fetched = store.get_to_path(
        "snapshots/a/0.yxmd", tmp_path / "out" / "0.yxmd", sha256=_sha(data)
    )

    assert stored.size == fetched.size == len(data)
    assert stored.sha256 == fetched.sha256 == _sha(data)
    assert (tmp_path / "out" / "0.yxmd").read_bytes() == data
    assert store.sha256("snapshots/a/0.yxmd") == _sha(data)
    assert store.exists("snapshots/a/0.yxmd")
    assert not store.exists("snapshots/a/1.yxmd")


def test_put_refuses_a_source_that_does_not_match(store: ObjectStore, tmp_path: Path) -> None:
    source = _write(tmp_path / "in.bin", b"changed")

    with pytest.raises(ObjectIntegrityError):
        store.put_file("k/v", source, sha256=_sha(b"original"))
    assert not store.exists("k/v")


def test_get_refuses_content_that_does_not_match(store: ObjectStore, tmp_path: Path) -> None:
    store.put_bytes("k/v", b"payload")
    destination = tmp_path / "downloads" / "out.bin"

    with pytest.raises(ObjectIntegrityError):
        store.get_to_path("k/v", destination, sha256=_sha(b"something else"))
    assert not destination.parent.exists() or list(destination.parent.iterdir()) == []


def test_missing_objects_raise_not_found(store: ObjectStore, tmp_path: Path) -> None:
    with pytest.raises(ObjectNotFoundError):
        store.get_to_path("missing/key", tmp_path / "x")
    with pytest.raises(FileNotFoundError):
        store.read_bytes("missing/key", max_bytes=10)
    with pytest.raises(ObjectNotFoundError):
        store.open_stream("missing/key")


def test_bytes_streams_and_overwrites(store: ObjectStore) -> None:
    payload = os.urandom(2 * 1024 * 1024 + 5)
    store.put_bytes("a/b.bin", b"first")
    store.put_bytes("a/b.bin", payload)

    with store.open_stream("a/b.bin") as stream:
        pieces = []
        while chunk := stream.read(64 * 1024):
            pieces.append(chunk)
    assert b"".join(pieces) == payload
    assert store.read_bytes("a/b.bin", max_bytes=len(payload)) == payload
    with pytest.raises(ObjectIntegrityError):
        store.read_bytes("a/b.bin", max_bytes=len(payload) - 1)


def test_listing_and_deleting_respect_prefix_boundaries(store: ObjectStore) -> None:
    for key in ("p/a/1", "p/a/sub/2", "p/ab/3", "q/4"):
        store.put_bytes(key, key.encode())

    assert [info.key for info in store.list_prefix("p/a/")] == ["p/a/1", "p/a/sub/2"]
    assert [info.key for info in store.list_prefix("p/a")] == ["p/a/1", "p/a/sub/2", "p/ab/3"]
    assert {info.size for info in store.list_prefix("p/a/")} == {5, 9}
    assert all(info.modified > 0 for info in store.list_prefix("p/"))

    assert store.delete_prefix("p/a/") == 2
    assert [info.key for info in store.list_prefix("")] == ["p/ab/3", "q/4"]
    assert store.delete_prefix("p/a/") == 0


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/abs",
        "a/../b",
        "..",
        "a\\b",
        "a//b",
        "./a",
        "a/.",
        "a\x00b",
        "a/b.",
        "a/b ",
        "x" * 1025,
    ],
)
def test_unsafe_keys_are_rejected(store: ObjectStore, key: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Object key"):
        store.put_bytes(key, b"x")
    with pytest.raises(ValueError, match="Object key"):
        store.exists(key)
    with pytest.raises(ValueError, match="Object key"):
        store.get_to_path(key, tmp_path / "x")
    if key:
        with pytest.raises(ValueError, match="Object key"):
            list(store.list_prefix(key + "/"))


def test_store_reports_ready(store: ObjectStore) -> None:
    store.check()
    assert "AccountKey" not in store.description


# --- Implementation specifics --------------------------------------------------------------


def test_blob_store_creates_its_container_and_records_digests(tmp_path: Path) -> None:
    container = FakeContainer()
    store = fake_blob_store(container)
    source = _write(tmp_path / "f", b"content")

    store.put_file("snapshots/s/0.xml", source)

    assert container.created
    record = container.blobs["snapshots/s/0.xml"]
    assert record.metadata == {"sha256": _sha(b"content")}
    assert record.options["validate_content"] is True
    assert record.options["content_settings"]["content_md5"] == bytearray(
        hashlib.md5(b"content", usedforsecurity=False).digest()
    )
    assert container.streamed == [True]


def test_blob_store_tolerates_a_container_created_concurrently() -> None:
    container = FakeContainer()
    container.created = True
    original_exists = container.exists
    container.exists = lambda **_kwargs: False  # type: ignore[method-assign]
    store = fake_blob_store(container)

    store.put_bytes("k", b"v")
    container.exists = original_exists  # type: ignore[method-assign]
    store.check()


def test_blob_store_detects_tampering_against_the_recorded_digest(tmp_path: Path) -> None:
    container = FakeContainer()
    store = fake_blob_store(container)
    store.put_bytes("k/v", b"original")
    container.blobs["k/v"].data = b"tampered"

    with pytest.raises(ObjectIntegrityError):
        store.get_to_path("k/v", tmp_path / "out")
    with pytest.raises(ObjectIntegrityError):
        store.read_bytes("k/v", max_bytes=100)
    assert not (tmp_path / "out").exists()


def test_blob_store_ignores_unsafe_names_written_by_other_clients() -> None:
    container = FakeContainer()
    store = fake_blob_store(container)
    store.put_bytes("p/ok", b"1")
    container.blobs["p/../escape"] = FakeRecord(b"2", {}, datetime.now(UTC))

    assert [info.key for info in store.list_prefix("p/")] == ["p/ok"]


def test_blob_store_reports_an_unreachable_account() -> None:
    class Unreachable(FakeContainer):
        def exists(self, **_kwargs: Any) -> bool:
            raise ConnectionError("no route to host")

    with pytest.raises(OSError, match="unreachable"):
        fake_blob_store(Unreachable()).check()


def test_local_store_lays_keys_out_like_the_state_directory(tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path)
    store.put_bytes("snapshots/abc/0.yxmd", b"x")

    assert (tmp_path / "snapshots" / "abc" / "0.yxmd").read_bytes() == b"x"


def test_local_store_refuses_linked_paths(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symbolic links is not permitted here")

    with pytest.raises(OSError, match="link"):
        LocalObjectStore(root).put_bytes("link/file", b"x")
    assert list(outside.iterdir()) == []


def test_validate_key_accepts_artifact_names() -> None:
    assert validate_key("publications/r/d/Sales Workflow/notebook-content.py")


def test_local_backend_has_no_shared_store() -> None:
    assert object_store_from_settings(Settings()) is None


# --- Shared snapshots and publications across replicas -------------------------------------


SHARED_KINDS = ["shared-dir", "fake-blob", "azurite"]


@pytest.fixture(params=SHARED_KINDS)
def shared(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[ObjectStore]:
    kind = request.param
    if kind == "shared-dir":
        yield LocalObjectStore(tmp_path / "shared")
    elif kind == "fake-blob":
        yield fake_blob_store()
    else:
        if not BLOB_CONNECTION_STRING:
            pytest.skip("ACCELERATOR_TEST_BLOB_CONNECTION_STRING is not set")
        yield from _azurite_store()


@dataclass
class Replicas:
    api: RunService
    worker: RunService
    api_cache: Path
    worker_cache: Path


@pytest.fixture
def replicas(shared: ObjectStore, tmp_path: Path) -> Iterator[Replicas]:
    """Two services over one state store with separate caches, like an API and a worker."""
    state = tmp_path / "state"
    api_cache, worker_cache = tmp_path / "api-cache", tmp_path / "worker-cache"
    api = RunService(state, objects=shared, object_cache_dir=api_cache)
    worker = RunService(state, objects=shared, object_cache_dir=worker_cache)
    try:
        yield Replicas(api, worker, api_cache, worker_cache)
    finally:
        api.close()
        worker.close()


def _stored_source_paths(service: RunService, snapshot_id: str) -> list[str]:
    from accelerator.runtime.models import SnapshotPreview

    with closing(sqlite3.connect(service.database)) as connection:
        (preview,) = connection.execute(
            "SELECT preview FROM snapshots WHERE id=?", (snapshot_id,)
        ).fetchone()
    return [item.source_path for item in SnapshotPreview.model_validate_json(preview).workflows]


@pytest.mark.parametrize("source", [ALTERYX, POWERCENTER, IDMC], ids=["alteryx", "pc", "idmc"])
def test_a_snapshot_previewed_on_the_api_runs_on_a_worker(
    replicas: Replicas, tmp_path: Path, source: Path
) -> None:
    staged_source = tmp_path / "upload" / source.name
    shutil.copytree(source, staged_source)
    preview = replicas.api.preview(staged_source)
    run = replicas.api.create_run(preview.snapshot_id)
    # Neither the upload nor the API replica's cache is visible to the worker.
    shutil.rmtree(staged_source)
    shutil.rmtree(replicas.api_cache)

    replicas.worker.execute(run.id)

    completed = replicas.worker.get_run(run.id)
    assert completed.status == "completed", completed.error
    assert completed.result is not None and completed.result.assessments
    assert all(
        path == f"snapshots/{preview.snapshot_id}/{index}{item.extension}"
        for index, (path, item) in enumerate(
            zip(
                _stored_source_paths(replicas.api, preview.snapshot_id),
                preview.workflows,
                strict=True,
            )
        )
    )
    assert (replicas.worker_cache / "snapshots" / preview.snapshot_id).is_dir()
    assert not (tmp_path / "state" / "snapshots").exists()

    with RunService(tmp_path / "single-host") as local:
        local_run = local.create_run(local.preview(source).snapshot_id)
        local.execute(local_run.id)
        expected = local.get_run(local_run.id)
    assert expected.result is not None
    assert [a.model_dump() for a in completed.result.assessments] == [
        a.model_dump() for a in expected.result.assessments
    ]


def test_a_tampered_shared_snapshot_fails_the_run(replicas: Replicas, tmp_path: Path) -> None:
    preview = replicas.api.preview(POWERCENTER)
    run = replicas.api.create_run(preview.snapshot_id)
    key = f"snapshots/{preview.snapshot_id}/0{preview.workflows[0].extension}"
    replicas.api.object_store.put_bytes(key, b"<tampered/>")  # type: ignore[union-attr]

    replicas.worker.execute(run.id)

    failed = replicas.worker.get_run(run.id, include_result=False)
    assert failed.status == "failed"
    assert failed.error is not None and "changed" in failed.error


def test_a_damaged_cache_copy_is_fetched_again(replicas: Replicas) -> None:
    preview = replicas.api.preview(POWERCENTER)
    cached = replicas.api_cache / "snapshots" / preview.snapshot_id
    first = next(path for path in cached.iterdir() if path.is_file())
    first.write_bytes(b"bit rot")

    loaded = replicas.api.snapshot_preview(preview.snapshot_id)
    replicas.api.create_run(loaded.snapshot_id)

    assert first.read_bytes() != b"bit rot"


def test_a_publication_round_trips_between_replicas(replicas: Replicas, tmp_path: Path) -> None:
    run = replicas.api.create_run(replicas.api.preview(POWERCENTER).snapshot_id)
    replicas.worker.execute(run.id)
    publication = replicas.worker.publish_artifacts(run.id)
    worker_package = replicas.worker.publication_package(run.id, publication.digest)
    # Publishing twice is idempotent: same digest, nothing re-uploaded differently.
    assert replicas.worker.publish_artifacts(run.id).digest == publication.digest

    verified = replicas.api.verify_publication(run.id, publication.digest)

    assert verified.root.is_relative_to(replicas.api_cache)
    assert replicas.api.publication_package(run.id, publication.digest) == worker_package
    with RunService(tmp_path / "single-host", artifact_root=tmp_path / "artifacts") as local:
        local_run = local.create_run(local.preview(POWERCENTER).snapshot_id)
        local.execute(local_run.id)
        local_publication = local.publish_artifacts(local_run.id)
        local_manifest = (local_publication.root / MANIFEST_NAME).read_bytes()
    # Same artifact tree as a single-host publication (contents embed the run ID).
    shared_files = json.loads((verified.root / MANIFEST_NAME).read_bytes())["files"]
    local_files = json.loads(local_manifest)["files"]
    assert [(f["path"], f["size_bytes"]) for f in shared_files] == [
        (f["path"], f["size_bytes"]) for f in local_files
    ]


def test_a_tampered_shared_publication_is_refused(replicas: Replicas) -> None:
    run = replicas.api.create_run(replicas.api.preview(POWERCENTER).snapshot_id)
    replicas.worker.execute(run.id)
    publication = replicas.worker.publish_artifacts(run.id)
    store = replicas.worker.object_store
    assert store is not None
    prefix = f"publications/{run.id}/{publication.digest}/"
    victim = next(
        info.key for info in store.list_prefix(prefix) if not info.key.endswith(MANIFEST_NAME)
    )
    store.put_bytes(victim, b"tampered")

    with pytest.raises(ValueError, match="changed"):
        replicas.api.verify_publication(run.id, publication.digest)


# --- Retention -----------------------------------------------------------------------------


def test_sweep_deletes_only_unreferenced_settled_objects() -> None:
    store = fake_blob_store()
    run, other_run = "a" * 32, "b" * 32
    for key in (
        "snapshots/live/0.xml",
        "snapshots/gone/0.xml",
        f"publications/{run}/d1/file",
        f"publications/{run}/d1/{MANIFEST_NAME}",
        f"publications/{run}/d2/partial-upload",
        f"publications/{other_run}/d3/{MANIFEST_NAME}",
    ):
        store.put_bytes(key, b"x")
    later = time.time() + 2 * 24 * 60 * 60

    fresh = sweep_objects(store, {"live"}, {run}, dry_run=False)
    planned = sweep_objects(store, {"live"}, {run}, dry_run=True, now=later)
    swept = sweep_objects(store, {"live"}, {run}, dry_run=False, now=later)

    assert fresh.objects_deleted == 0
    assert planned.objects_deleted == swept.objects_deleted == 3
    assert [info.key for info in store.list_prefix("")] == [
        f"publications/{run}/d1/file",
        f"publications/{run}/d1/{MANIFEST_NAME}",
        "snapshots/live/0.xml",
    ]


def test_cache_prune_keeps_recent_entries_and_evicts_the_coldest(tmp_path: Path) -> None:
    cache = ObjectCache(tmp_path, max_bytes=150, min_idle_seconds=60, max_idle_seconds=3600)
    entries = {}
    for name, age in (("old", 600), ("warm", 300), ("hot", 0)):
        entry = cache.entry("snapshots", name)
        _write(entry / "0.xml", b"x" * 100)
        cache.touch(entry)
        marker = entry.with_name(f".{name}.last-used")
        stamp = time.time() - age
        os.utime(marker, (stamp, stamp))
        entries[name] = entry

    report = cache.prune()

    assert report.entries_deleted == 2
    assert not entries["old"].exists() and not entries["warm"].exists()
    assert entries["hot"].exists()
    assert cache.prune(live_snapshots=set()).entries_deleted == 0


def test_retention_sweeps_shared_objects_of_deleted_snapshots(
    replicas: Replicas, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview = replicas.api.preview(POWERCENTER)
    store = replicas.api.object_store
    assert store is not None
    assert list(store.list_prefix(f"snapshots/{preview.snapshot_id}/"))
    future = time.time() + 400 * 24 * 60 * 60
    monkeypatch.setattr(time, "time", lambda: future)

    report = replicas.worker.collect_garbage(max_age_days=1, dry_run=False)

    assert report.snapshots_deleted == 1
    assert report.objects_deleted >= 1
    assert not list(store.list_prefix(f"snapshots/{preview.snapshot_id}/"))


def test_open_stream_does_not_read_ahead_the_whole_blob() -> None:
    container = FakeContainer()
    store = fake_blob_store(container)
    store.put_bytes("big", b"y" * (4 * 1024 * 1024))
    pulled: list[int] = []
    original = FakeDownloader.chunks

    def counting(self: FakeDownloader) -> Iterator[bytes]:
        for chunk in original(self):
            pulled.append(len(chunk))
            yield chunk

    FakeDownloader.chunks = counting  # type: ignore[method-assign]
    try:
        with store.open_stream("big") as stream:
            assert stream.read(10) == b"y" * 10
    finally:
        FakeDownloader.chunks = original  # type: ignore[method-assign]
    assert sum(pulled) < 4 * 1024 * 1024


def test_readiness_reports_an_unreachable_object_store(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from accelerator.server.api import app

    class Unreachable(FakeContainer):
        def exists(self, **_kwargs: Any) -> bool:
            raise ConnectionError("no route to host")

    previous = getattr(app.state, "run_service", None)
    healthy = RunService(tmp_path / "ok", objects=fake_blob_store())
    broken = RunService(tmp_path / "broken", objects=fake_blob_store(Unreachable()))
    try:
        with TestClient(app, base_url="http://localhost") as client:
            app.state.run_service = healthy
            assert client.get("/readyz").status_code == 200
            app.state.run_service = broken
            response = client.get("/readyz")
        assert response.status_code == 503
        assert "object_store" in response.text
    finally:
        healthy.close()
        broken.close()
        if previous is None:
            del app.state.run_service
        else:
            app.state.run_service = previous


def test_relative_state_directories_resolve_object_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    store = fake_blob_store()
    with (
        RunService(Path("state"), objects=store, object_cache_dir=Path("api-cache")) as api,
        RunService(Path("state"), objects=store, object_cache_dir=Path("worker-cache")) as worker,
    ):
        run = api.create_run(api.preview(POWERCENTER).snapshot_id)
        worker.execute(run.id)
        assert worker.get_run(run.id, include_result=False).status == "completed"
