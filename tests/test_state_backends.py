"""Contract suite every state backend must pass: SQLite always, PostgreSQL when available.

Set ``ACCELERATOR_TEST_DATABASE_URL`` (a disposable database: every test drops the
accelerator tables) to run the PostgreSQL half; otherwise it is skipped.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from accelerator.runtime.audit import AuditLog
from accelerator.runtime.db import (
    DB_ERRORS,
    LATEST_SCHEMA_VERSION,
    SchemaVersionError,
    StateConfig,
    applied_schema_version,
)
from accelerator.runtime.db.postgres import translate
from accelerator.runtime.db.postgres_schema import MIGRATIONS as POSTGRES_MIGRATIONS
from accelerator.runtime.limits import QueueFullError
from accelerator.runtime.principal import Principal
from accelerator.runtime.repository import RunRepository
from accelerator.runtime.runs import RunService
from accelerator.runtime.store import RunStore
from accelerator.settings import Settings

DATABASE_URL = os.environ.get("ACCELERATOR_TEST_DATABASE_URL", "").strip()
SAMPLE = Path(__file__).parents[1] / "alteryx-workflows" / "sample_alteryx_workflow.yxmd"
LEASE = 300.0
_TABLES = (
    "schema_version",
    "snapshots",
    "runs",
    "cache",
    "ir_cache",
    "capacity_inputs",
    "capacity_settings",
    "target_evaluations",
    "neutral_assessments",
    "generation_jobs",
    "source_capacity_results",
    "feature_flags",
    "pricing_config",
    "audit_events",
)

BACKENDS = [
    "sqlite",
    pytest.param(
        "postgres",
        marks=pytest.mark.skipif(
            not DATABASE_URL, reason="set ACCELERATOR_TEST_DATABASE_URL to test PostgreSQL"
        ),
    ),
]


def _reset_postgres() -> None:
    import psycopg

    with psycopg.connect(DATABASE_URL, autocommit=True) as connection:
        connection.execute(f"DROP TABLE IF EXISTS {', '.join(_TABLES)} CASCADE")
        connection.execute("DROP FUNCTION IF EXISTS accelerator_audit_append_only() CASCADE")


@pytest.fixture(params=BACKENDS)
def config(request: pytest.FixtureRequest) -> StateConfig:
    if request.param == "sqlite":
        return StateConfig()
    _reset_postgres()
    return StateConfig(
        backend="postgres",
        database_url=DATABASE_URL,
        pool_size=12,
        application_name="accelerator-test",
        auto_migrate=True,
    )


@pytest.fixture
def open_store(tmp_path: Path, config: StateConfig) -> Iterator[Callable[[], RunStore]]:
    stores: list[RunStore] = []

    def factory() -> RunStore:
        stores.append(RunStore(tmp_path / "state", state=config))
        return stores[-1]

    yield factory
    for store in stores:
        store.close()


@pytest.fixture
def store(open_store: Callable[[], RunStore]) -> RunStore:
    return open_store()


def _owner(subject: str, tenant: str | None, *, admin: bool = False) -> Principal:
    roles = frozenset({"admin"} if admin else {"operator"})
    return Principal(subject, tenant, None, roles, "oidc")  # type: ignore[arg-type]


def _insert_run(
    repository: RunRepository,
    identity: str,
    *,
    principal: Principal | None = None,
    max_queued: int = 1000,
) -> None:
    repository.insert_run(identity, "snap", 1, {}, {}, principal, max_queued=max_queued)


def _set(store: RunStore, sql: str, *parameters: object) -> None:
    with store.connection() as connection:
        connection.execute(sql, parameters)


# Schema


def test_both_schema_chains_end_at_the_same_version() -> None:
    assert POSTGRES_MIGRATIONS[-1][0] == LATEST_SCHEMA_VERSION


def test_migrations_are_idempotent(store: RunStore, config: StateConfig, tmp_path: Path) -> None:
    assert store.schema_version() == LATEST_SCHEMA_VERSION
    assert store.backend.migrate() == LATEST_SCHEMA_VERSION
    _insert_run(RunRepository(store), "kept")
    reopened = RunStore(tmp_path / "state", state=config)
    try:
        assert reopened.schema_version() == LATEST_SCHEMA_VERSION
        assert reopened.list_runs()[1] == 1
        reopened.check_ready()
    finally:
        reopened.close()
    assert applied_schema_version(config, tmp_path / "state") == LATEST_SCHEMA_VERSION


@pytest.mark.skipif(not DATABASE_URL, reason="set ACCELERATOR_TEST_DATABASE_URL")
def test_postgres_replicas_starting_together_migrate_once(tmp_path: Path) -> None:
    _reset_postgres()
    config = StateConfig(backend="postgres", database_url=DATABASE_URL, auto_migrate=True)
    with ThreadPoolExecutor(6) as pool:
        stores = list(pool.map(lambda _index: RunStore(tmp_path, state=config), range(6)))
    try:
        assert {store.schema_version() for store in stores} == {LATEST_SCHEMA_VERSION}
    finally:
        for store in stores:
            store.close()


@pytest.mark.skipif(not DATABASE_URL, reason="set ACCELERATOR_TEST_DATABASE_URL")
def test_postgres_fails_fast_when_the_schema_is_behind(tmp_path: Path) -> None:
    _reset_postgres()
    config = StateConfig(backend="postgres", database_url=DATABASE_URL)
    with pytest.raises(SchemaVersionError, match="tool db migrate"):
        RunStore(tmp_path, state=config)
    assert applied_schema_version(config, tmp_path) == 0
    RunStore(tmp_path, state=config, migrate=True).close()
    RunStore(tmp_path, state=config).close()


# Runs and ownership


def test_runs_are_listed_and_read_within_their_owners_scope(store: RunStore) -> None:
    repository = RunRepository(store)
    alice, bob = _owner("alice", "t1"), _owner("bob", "t1")
    admin = _owner("root", "t1", admin=True)
    _insert_run(repository, "a1", principal=alice)
    _insert_run(repository, "b1", principal=bob)
    _insert_run(repository, "other-tenant", principal=_owner("carol", "t2"))
    _insert_run(repository, "local")

    alice_scope = alice.run_scope()
    rows, total = store.list_runs(scope=alice_scope)
    assert ([row["id"] for row in rows], total) == (["a1"], 1)
    assert store.run_visible("a1", alice_scope)
    assert not store.run_visible("b1", alice_scope)
    with pytest.raises(KeyError):
        repository.read_run("b1", include_result=False, scope=alice_scope)
    run, basis = repository.read_run("a1", include_result=False, scope=alice_scope)
    assert (run.id, run.status, basis) == ("a1", "queued", None)

    admin_rows, admin_total = store.list_runs(scope=admin.run_scope())
    assert admin_total == 3
    assert {row["id"] for row in admin_rows} == {"a1", "b1", "local"}
    assert store.list_runs()[1] == 4
    assert store.list_runs(limit=1, offset=1)[0][0]["id"] in {"a1", "b1", "other-tenant", "local"}
    assert repository.queue_depth()["run"] == {"queued": 4, "running": 0}


def test_cache_round_trips_text_with_placeholder_characters(store: RunStore) -> None:
    payload = "100% ? 'quoted' \u00e9"
    store.cache_put("cache", "key?", payload)
    store.cache_put("ir_cache", "key?", "{}")
    store.cache_put("cache", "key?", payload + "!")
    assert store.cache_get("cache", "key?") == payload + "!"
    assert store.cache_has("ir_cache", "key?")
    assert store.cache_get("cache", "missing") is None


# Claims, leases, and fencing


def test_claims_are_fenced_by_epoch_and_status(store: RunStore) -> None:
    repository = RunRepository(store)
    _insert_run(repository, "run")
    epoch = repository.claim_run("run", max_attempts=5, lease_seconds=LEASE)
    assert epoch == 1
    assert repository.claim_run("run", max_attempts=5, lease_seconds=LEASE) is None
    assert repository.record_run_progress("run", 1, 1, 0, LEASE)
    assert repository.run_lease("run", 1) is not None

    _set(store, "UPDATE runs SET lease=? WHERE id=?", time.time() - 1, "run")
    assert repository.claim_run("run", max_attempts=5, lease_seconds=LEASE) == 2
    assert not repository.renew_run_lease("run", 1, LEASE)
    assert repository.run_lease("run", 1) is None
    assert not repository.fail_run("run", 1, "stale worker")

    assert repository.release_run("run", 2)
    assert repository.claim_next_runs(5, max_attempts=5, lease_seconds=LEASE) == [("run", 3)]
    assert repository.cancel_run("run")
    assert not repository.complete_run(
        "run",
        3,
        result_json="{}",
        timings={},
        basis="static_mapping",
        neutral_json="{}",
        source_capacity=[],
    )
    assert repository.read_run("run", include_result=False, scope=None)[0].status == "cancelled"


def test_completed_run_commits_its_result_under_the_claim(store: RunStore) -> None:
    repository = RunRepository(store)
    _insert_run(repository, "run")
    epoch = repository.claim_run("run", max_attempts=5, lease_seconds=LEASE)
    assert epoch is not None
    assert repository.complete_run(
        "run",
        epoch,
        result_json='{"workflow_count": 0}',
        timings={"total_ms": 1.5},
        basis="static_mapping",
        neutral_json='{"neutral": true}',
        source_capacity=[],
    )
    run, basis = repository.read_run("run", include_result=False, scope=None)
    assert (run.status, run.timings, basis) == ("completed", {"total_ms": 1.5}, "static_mapping")
    assert repository.neutral_assessment("run") == '{"neutral": true}'
    assert repository.pending_runs() == []


def test_runs_interrupted_too_often_are_failed_not_claimed(store: RunStore) -> None:
    repository = RunRepository(store)
    _insert_run(repository, "poison")
    _insert_run(repository, "healthy")
    _set(store, "UPDATE runs SET attempts=5 WHERE id=?", "poison")
    assert repository.claim_next_runs(5, max_attempts=5, lease_seconds=LEASE) == [("healthy", 1)]
    poison = repository.read_run("poison", include_result=False, scope=None)[0]
    assert poison.status == "failed"
    assert poison.error is not None and "abandoned after 5" in poison.error


def test_batch_claims_take_the_oldest_work_first(store: RunStore) -> None:
    repository = RunRepository(store)
    for index in range(4):
        _insert_run(repository, f"run-{index}")
        _set(store, "UPDATE runs SET created_at=? WHERE id=?", float(index), f"run-{index}")
    first = repository.claim_next_runs(2, max_attempts=5, lease_seconds=LEASE)
    second = repository.claim_next_runs(5, max_attempts=5, lease_seconds=LEASE)
    assert [identity for identity, _epoch in first] == ["run-0", "run-1"]
    assert [identity for identity, _epoch in second] == ["run-2", "run-3"]
    assert repository.claim_next_runs(5, max_attempts=5, lease_seconds=LEASE) == []


def test_concurrent_claimers_never_claim_the_same_run(store: RunStore) -> None:
    repository = RunRepository(store)
    for index in range(24):
        _insert_run(repository, f"run-{index:02d}")
    claimed: list[str] = []
    lock = threading.Lock()
    start = threading.Barrier(8)

    def claimer() -> None:
        start.wait()
        while batch := repository.claim_next_runs(3, max_attempts=5, lease_seconds=LEASE):
            with lock:
                claimed.extend(identity for identity, _epoch in batch)

    with ThreadPoolExecutor(8) as pool:
        for future in [pool.submit(claimer) for _ in range(8)]:
            future.result()
    assert sorted(claimed) == [f"run-{index:02d}" for index in range(24)]

    _insert_run(repository, "contended")
    barrier = threading.Barrier(8)

    def claim_one(_index: int) -> int | None:
        barrier.wait()
        return repository.claim_run("contended", max_attempts=5, lease_seconds=LEASE)

    with ThreadPoolExecutor(8) as pool:
        epochs = list(pool.map(claim_one, range(8)))
    assert sorted(epoch for epoch in epochs if epoch is not None) == [1]


# Admission


def test_queue_cap_holds_under_concurrent_submissions(store: RunStore) -> None:
    repository = RunRepository(store)
    barrier = threading.Barrier(12)

    def submit(index: int) -> bool:
        barrier.wait()
        try:
            if index % 2:
                _insert_run(repository, f"run-{index}", max_queued=5)
            else:
                repository.queue_generation_job(
                    f"job-{index}", f"run-for-job-{index}", "notebook", max_queued=5
                )
        except QueueFullError:
            return False
        return True

    with ThreadPoolExecutor(12) as pool:
        accepted = list(pool.map(submit, range(12)))
    assert accepted.count(True) == 5
    depth = repository.queue_depth()
    assert depth["run"]["queued"] + depth["generation_job"]["queued"] == 5


def test_generation_jobs_are_deduplicated_per_run_and_target(store: RunStore) -> None:
    repository = RunRepository(store)
    barrier = threading.Barrier(6)

    def queue(index: int) -> str:
        barrier.wait()
        existing = repository.queue_generation_job(
            f"job-{index}", "run", "notebook", max_queued=100
        )
        return f"job-{index}" if existing is None else existing.id

    with ThreadPoolExecutor(6) as pool:
        job_ids = set(pool.map(queue, range(6)))
    assert len(job_ids) == 1
    (job_id,) = job_ids
    with pytest.raises(DB_ERRORS), store.connection() as connection:
        connection.execute(
            """INSERT INTO generation_jobs (id, run_id, target, status, created_at)
            VALUES ('duplicate', 'run', 'notebook', 'queued', 0)"""
        )

    claimed = repository.claim_next_generation_jobs(5, max_attempts=5, lease_seconds=LEASE)
    assert claimed == [(job_id, "run", "notebook", 1)]
    assert repository.complete_generation_job(job_id, 1, "[]")
    assert repository.queue_generation_job("next", "run", "notebook", max_queued=100) is None
    assert [job.status for job in repository.generation_jobs("run")] == ["completed", "queued"]


# Audit


def test_audit_trail_is_append_only(store: RunStore) -> None:
    audit = AuditLog(store, actor=lambda: "tester")
    audit.record("run.create", run_id="run", details={"workflow_count": 2})
    page = audit.page()
    assert (page.total, page.events[0].action, page.events[0].details) == (
        1,
        "run.create",
        {"workflow_count": 2},
    )
    for statement in ("UPDATE audit_events SET actor='forged'", "DELETE FROM audit_events"):
        with pytest.raises(DB_ERRORS, match="append-only"), store.connection() as connection:
            connection.execute(statement)
    assert audit.page().events[0].actor == "tester"


# Fleet coordination


def test_retention_lock_admits_one_holder(store: RunStore, config: StateConfig) -> None:
    with store.exclusive("retention") as first, store.exclusive("retention") as second:
        assert first
        # SQLite serves one host and always grants it; PostgreSQL admits one session.
        assert second is (config.backend == "sqlite")
    with store.exclusive("retention") as again:
        assert again


def test_queued_work_wakes_listening_workers(store: RunStore, config: StateConfig) -> None:
    listener = store.work_listener()
    if config.backend == "sqlite":
        assert listener is None
        return
    assert listener is not None
    try:
        assert not listener.wait(0.2)
        _insert_run(RunRepository(store), "wake")
        assert listener.wait(5.0)
    finally:
        listener.close()


def test_garbage_collection_removes_expired_runs(store: RunStore) -> None:
    repository = RunRepository(store)
    _insert_run(repository, "old")
    _insert_run(repository, "busy")
    _set(store, "UPDATE runs SET status='completed', created_at=0 WHERE id=?", "old")
    _set(store, "INSERT INTO snapshots (id, preview, created_at) VALUES ('stale', '{}', 0)")
    report = store.collect_garbage(max_age_days=1, max_cache_bytes=10**9)
    assert (report.runs_deleted, report.snapshots_deleted) == (1, 1)
    assert {row["id"] for row in store.list_runs()[0]} == {"busy"}


def test_run_service_assesses_end_to_end(tmp_path: Path, config: StateConfig) -> None:
    with RunService(tmp_path / "state", state=config) as service:
        snapshot = service.preview(SAMPLE).snapshot_id
        run = service.create_run(snapshot)
        work = service.claim_work(4)
        assert [(item.kind, item.identity) for item in work] == [("run", run.id)]
        service.execute_claimed(work[0])
        completed = service.get_run(run.id)
        assert completed.status == "completed"
        assert completed.result is not None and completed.result.workflow_count >= 1
        capacity = service.get_capacity(run.id)
        assert capacity is not None
        assert [event.action for event in service.audit_events().events] == ["run.create"]
        service.check_ready()


def test_state_config_follows_settings() -> None:
    settings = Settings.from_environment(
        {
            "ACCELERATOR_STATE_BACKEND": "postgres",
            "ACCELERATOR_DATABASE_URL": "postgresql://user@db/accelerator",
            "ACCELERATOR_DB_POOL_SIZE": "7",
            "ACCELERATOR_DB_AUTO_MIGRATE": "true",
            "ACCELERATOR_INSTANCE_ID": "replica-3",
        }
    )
    config = StateConfig.from_settings(settings)
    assert (config.backend, config.pool_size, config.auto_migrate) == ("postgres", 7, True)
    assert config.application_name == "accelerator-all-replica-3"
    assert not StateConfig.from_settings(Settings.from_environment({})).auto_migrate


def test_postgres_translation_leaves_literals_alone() -> None:
    assert translate("SELECT '?', 50 % 7 FROM t WHERE a=? AND b IS ?", True) == (
        "SELECT '?', 50 %% 7 FROM t WHERE a=%s AND b IS NOT DISTINCT FROM %s"
    )
    assert translate("SELECT 'it''s ?' WHERE x LIKE '%a'", False) == (
        "SELECT 'it''s ?' WHERE x LIKE '%a'"
    )
