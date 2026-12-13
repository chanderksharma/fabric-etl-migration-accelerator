"""Worker loop that claims and executes queued runs and generation jobs, plus retention.

The same loop runs inside the API process (``ACCELERATOR_ROLE=all``, the default) and in
standalone worker processes (``tool worker``, ``ACCELERATOR_ROLE=worker``). It claims at most
as much work as it has free slots; claims lock their rows, so any number of workers can
share one PostgreSQL queue without ever running the same run or job twice.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, suppress
from pathlib import Path
from types import FrameType

from starlette.concurrency import run_in_threadpool

from accelerator.runtime.db import DB_ERRORS
from accelerator.runtime.models import ClaimedWork
from accelerator.runtime.runs import RunService
from accelerator.settings import Settings

WORKER_RETRY_SECONDS = 5.0
WORKER_IDLE_POLL_SECONDS = 2.0
WORKER_ACTIVE_POLL_SECONDS = 0.15
LISTEN_TIMEOUT_SECONDS = 1.0
GC_MAX_CACHE_BYTES = 512 * 1024 * 1024
# Fleet-wide try-lock name: one worker per database runs each retention pass.
GC_LOCK = "retention"
HEARTBEAT_FILE = "worker-heartbeat"
DEFAULT_DRAIN_SECONDS = 25.0
_GC_ERRORS: tuple[type[Exception], ...] = (OSError, ValueError, *DB_ERRORS)
# Server records keep the logger name operators already filter on.
logger = logging.getLogger("accelerator.server.api")

ServiceProvider = Callable[[], RunService]


class WorkerLoop:
    """Claim work into free executor slots until stopped; ``wakeup`` cuts the poll short."""

    def __init__(
        self,
        service: ServiceProvider,
        executor: ThreadPoolExecutor,
        concurrency: int,
        wakeup: asyncio.Event,
        *,
        heartbeat: Path | None = None,
    ) -> None:
        self._service = service
        self._executor = executor
        self._concurrency = concurrency
        self._wakeup = wakeup
        self._heartbeat = heartbeat
        self._stopping = False
        self.in_flight: dict[str, tuple[ClaimedWork, Future[None]]] = {}

    @property
    def stopping(self) -> bool:
        return self._stopping

    def stop(self) -> None:
        """Stop claiming; call on the event loop's thread."""
        self._stopping = True
        self._wakeup.set()

    async def run(self) -> None:
        while not self._stopping:
            self._wakeup.clear()
            try:
                self._reap()
                free = self._concurrency - len(self.in_flight)
                if free > 0:
                    service = self._service()
                    for work in await run_in_threadpool(service.claim_work, free):
                        future = self._executor.submit(service.execute_claimed, work)
                        self.in_flight[f"{work.key}@{work.epoch}"] = (work, future)
                self._beat()
            except Exception:
                logger.exception("Run worker loop failed; retrying")
                await self._sleep(WORKER_RETRY_SECONDS)
                continue
            await self._sleep(
                WORKER_ACTIVE_POLL_SECONDS if self.in_flight else WORKER_IDLE_POLL_SECONDS
            )

    async def drain(self, grace_seconds: float) -> list[ClaimedWork]:
        """Wait up to ``grace_seconds`` for in-flight work; return the claims still running."""
        pending = [asyncio.wrap_future(future) for _work, future in self.in_flight.values()]
        if pending and grace_seconds > 0:
            await asyncio.wait(pending, timeout=grace_seconds)
        self._reap()
        return [work for work, _future in self.in_flight.values()]

    def _reap(self) -> None:
        for key, (work, future) in list(self.in_flight.items()):
            if future.done():
                del self.in_flight[key]
                if not future.cancelled() and (error := future.exception()) is not None:
                    logger.error("Worker for %s failed", work.key, exc_info=error)

    def _beat(self) -> None:
        if self._heartbeat is not None:
            with suppress(OSError):
                self._heartbeat.touch()

    async def _sleep(self, seconds: float) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(self._wakeup.wait(), timeout=seconds)


def start_listener(
    service: RunService, loop: asyncio.AbstractEventLoop, wakeup: asyncio.Event
) -> Callable[[], None]:
    """Wake the loop on cross-replica work notifications; return a function that stops it.

    Polling still runs underneath, so a lost notification only delays work by one poll.
    """
    listener = service.work_listener()
    if listener is None:
        return lambda: None
    stopped = threading.Event()

    def listen() -> None:
        while not stopped.is_set():
            try:
                woke = listener.wait(LISTEN_TIMEOUT_SECONDS)
            except Exception:
                logger.exception("Work notification listener failed; retrying")
                stopped.wait(WORKER_RETRY_SECONDS)
                continue
            if woke:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(wakeup.set)
        listener.close()

    thread = threading.Thread(target=listen, name="accelerator-listen", daemon=True)
    thread.start()

    def stop() -> None:
        stopped.set()
        thread.join(timeout=LISTEN_TIMEOUT_SECONDS * 3)

    return stop


class RetentionLeadership:
    """Holds the fleet-wide retention lock for the life of the process once it wins it.

    With many workers on one PostgreSQL database exactly one runs retention each interval;
    when that process exits its session lock is released and another worker takes over at
    its next attempt. On SQLite the lock is always granted, so every pass runs as before.
    """

    def __init__(self) -> None:
        self._held: ExitStack | None = None

    def acquire(self, service: RunService) -> bool:
        if self._held is not None:
            return True
        stack = ExitStack()
        try:
            owner = stack.enter_context(service.exclusive(GC_LOCK))
        except BaseException:
            stack.close()
            raise
        if not owner:
            stack.close()
            return False
        self._held = stack
        return True

    def release(self) -> None:
        held, self._held = self._held, None
        if held is not None:
            with suppress(Exception):
                held.close()


def collect_garbage(
    service: RunService, settings: Settings, leadership: RetentionLeadership | None = None
) -> None:
    """Run one retention pass unless another worker sharing the database runs retention."""
    if service.closed:
        return
    single_pass = leadership is None
    lock = leadership or RetentionLeadership()
    try:
        if not lock.acquire(service):
            logger.info("Retention pass skipped: another worker runs retention")
            return
        service.collect_garbage(
            max_age_days=settings.retention_days,
            max_cache_bytes=GC_MAX_CACHE_BYTES,
            dry_run=False,
        )
    except _GC_ERRORS:
        logger.exception("Scheduled retention pass failed")
    finally:
        if single_pass:
            lock.release()


async def collect_garbage_periodically(service: ServiceProvider, settings: Settings) -> None:
    interval = settings.gc_interval_hours * 60 * 60
    leadership = RetentionLeadership()
    try:
        while True:
            await run_in_threadpool(collect_garbage, service(), settings, leadership)
            await asyncio.sleep(interval)
    finally:
        leadership.release()


def heartbeat_fresh(state_dir: Path, max_age_seconds: float) -> bool:
    """Whether a standalone worker in ``state_dir`` completed a loop recently."""
    try:
        modified = (state_dir / HEARTBEAT_FILE).stat().st_mtime
    except OSError:
        return False
    return time.time() - modified <= max_age_seconds


def _install_signal_handlers(
    loop: asyncio.AbstractEventLoop, stop: Callable[[], None]
) -> Callable[[], None]:
    """Route SIGINT and SIGTERM to ``stop``; return a function restoring the old handlers."""

    def handle(signum: int, _frame: FrameType | None) -> None:
        logger.info("Worker received signal %d; finishing in-flight work", signum)
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(stop)

    previous = {sig: signal.signal(sig, handle) for sig in (signal.SIGINT, signal.SIGTERM)}

    def restore() -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    return restore


async def serve_worker(
    settings: Settings,
    *,
    service: RunService | None = None,
    drain_seconds: float = DEFAULT_DRAIN_SECONDS,
    install_signal_handlers: bool = True,
    started: Callable[[WorkerLoop], None] | None = None,
) -> list[ClaimedWork]:
    """Run a standalone worker until stopped; return the claims it released unfinished.

    On SIGINT or SIGTERM it stops claiming, waits up to ``drain_seconds`` for in-flight
    work, then expires the leases of whatever is still running so another worker resumes it
    at once (the epoch fence discards anything this process writes afterwards).
    """
    owned = service is None
    active = service or RunService.from_settings(settings)
    loop = asyncio.get_running_loop()
    concurrency = settings.worker_concurrency
    executor = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="accelerator")
    wakeup = asyncio.Event()
    worker = WorkerLoop(
        lambda: active,
        executor,
        concurrency,
        wakeup,
        heartbeat=settings.state_dir / HEARTBEAT_FILE,
    )
    restore = (
        _install_signal_handlers(loop, worker.stop) if install_signal_handlers else lambda: None
    )
    stop_listening = start_listener(active, loop, wakeup)
    collector = (
        asyncio.create_task(collect_garbage_periodically(lambda: active, settings))
        if settings.gc_interval_hours > 0
        else None
    )
    logger.info(
        "Worker started: %d slots, %s state backend", concurrency, active.state_backend
    )
    if started is not None:
        started(worker)
    unfinished: list[ClaimedWork] = []
    try:
        await worker.run()
    finally:
        if collector is not None:
            collector.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await collector
        await run_in_threadpool(stop_listening)
        unfinished = await worker.drain(drain_seconds)
        for work in unfinished:
            try:
                await run_in_threadpool(active.release_claimed, work)
            except DB_ERRORS:
                logger.exception("Could not release %s %s", work.kind, work.identity)
            else:
                logger.warning(
                    "Released %s %s still running at shutdown", work.kind, work.identity
                )
        executor.shutdown(wait=not unfinished, cancel_futures=True)
        restore()
        if owned and not unfinished:
            active.close()
    logger.info("Worker stopped")
    return unfinished
