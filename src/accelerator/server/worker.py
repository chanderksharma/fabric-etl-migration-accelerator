"""Background worker loop that resumes queued runs and generation jobs, plus retention."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from accelerator.runtime.runs import RunService
from accelerator.settings import Settings

WORKER_RETRY_SECONDS = 5.0
WORKER_IDLE_POLL_SECONDS = 2.0
WORKER_ACTIVE_POLL_SECONDS = 0.15
GC_MAX_CACHE_BYTES = 512 * 1024 * 1024
# Server records keep the logger name operators already filter on.
logger = logging.getLogger("accelerator.server.api")


async def resume_pending(
    api: FastAPI,
    executor: ThreadPoolExecutor,
    concurrency: int,
    wakeup: asyncio.Event,
) -> None:
    """Submit pending runs and jobs to ``executor`` without exceeding ``concurrency``.

    A failed worker is retried after ``WORKER_RETRY_SECONDS``; queueing new work sets
    ``wakeup`` so it starts without waiting for the next poll.
    """
    futures: dict[str, Future[None]] = {}
    retry_after: dict[str, float] = {}
    while True:
        wakeup.clear()
        try:
            service = api.state.run_service
            pending_runs = await run_in_threadpool(service.pending)
            pending_jobs = await run_in_threadpool(service.pending_generation_jobs)
            work: list[tuple[str, Callable[[str], None], str]] = [
                *((identity, service.execute, identity) for identity in pending_runs),
                *(
                    (f"job:{job_id}", service.execute_generation_job, job_id)
                    for job_id in pending_jobs
                ),
            ]
            # Forget backoff for work that is no longer pending (finished or cancelled).
            waiting = {key for key, _execute, _identity in work}
            for key in list(retry_after):
                if key not in waiting:
                    del retry_after[key]
            for key, execute, identity in work:
                if (
                    key not in futures
                    and len(futures) < concurrency
                    and retry_after.get(key, 0) <= time.monotonic()
                ):
                    retry_after.pop(key, None)
                    futures[key] = executor.submit(execute, identity)
            for key, future in list(futures.items()):
                if future.done():
                    del futures[key]
                    if (error := future.exception()) is not None:
                        logger.error("Worker for %s failed", key, exc_info=error)
                        retry_after[key] = time.monotonic() + WORKER_RETRY_SECONDS
        except Exception:
            logger.exception("Run worker loop failed; retrying")
            await asyncio.sleep(WORKER_RETRY_SECONDS)
            continue
        wait_seconds = WORKER_ACTIVE_POLL_SECONDS if futures else WORKER_IDLE_POLL_SECONDS
        with suppress(TimeoutError):
            await asyncio.wait_for(wakeup.wait(), timeout=wait_seconds)


def collect_garbage(service: RunService, settings: Settings) -> None:
    if service.closed:
        return
    try:
        service.collect_garbage(
            max_age_days=settings.retention_days,
            max_cache_bytes=GC_MAX_CACHE_BYTES,
            dry_run=False,
        )
    except (OSError, ValueError, sqlite3.Error):
        logger.exception("Scheduled retention pass failed")


async def collect_garbage_periodically(api: FastAPI, settings: Settings) -> None:
    interval = settings.gc_interval_hours * 60 * 60
    while True:
        await run_in_threadpool(collect_garbage, api.state.run_service, settings)
        await asyncio.sleep(interval)
