"""One bounded thread pool per run service for all per-item work.

Runs, target evaluations, previews, and capacity estimates all submit items here, so the
number of items parsed or assessed at once is bounded by one setting rather than
multiplied by every concurrent run.

Python threads cannot be killed. An item abandoned after its time limit keeps its slot
until it returns on its own; only process isolation can reclaim it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor


class ItemPool:
    """Shared, bounded executor that runs nested submissions inline to avoid deadlock."""

    def __init__(self, max_workers: int) -> None:
        self.size = max(1, max_workers)
        self._executor = ThreadPoolExecutor(
            max_workers=self.size, thread_name_prefix="accelerator-item"
        )
        self._local = threading.local()

    @property
    def in_worker(self) -> bool:
        return bool(getattr(self._local, "active", False))

    def submit[T](self, fn: Callable[..., T], /, *args: object) -> Future[T]:
        return self._executor.submit(self._run, fn, *args)

    def map[S, T](self, fn: Callable[[S], T], items: Sequence[S]) -> list[T]:
        """Apply ``fn`` to every item in order, in parallel when that is safe and useful."""
        if len(items) <= 1 or self.size == 1 or self.in_worker:
            return [fn(item) for item in items]
        futures = [self.submit(fn, item) for item in items]
        try:
            return [future.result() for future in futures]
        finally:
            for future in futures:
                future.cancel()

    def shutdown(self) -> None:
        """Stop accepting work without waiting for items that may never return."""
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _run[T](self, fn: Callable[..., T], *args: object) -> T:
        self._local.active = True
        try:
            return fn(*args)
        finally:
            self._local.active = False
