"""Dependency-free in-process counters and histograms rendered in Prometheus text format.

Recording is always cheap and safe; exposure is opt-in (``ACCELERATOR_METRICS=1``) through
the API's ``/metrics`` route. Values are per process and reset on restart.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Iterable, Mapping

Labels = tuple[tuple[str, str], ...]
DURATION_BUCKETS = (0.1, 0.5, 1.0, 5.0, 15.0, 60.0, 300.0, 900.0, 3600.0)


def _labels(values: Mapping[str, str] | None) -> Labels:
    return tuple(sorted((values or {}).items()))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: Labels, extra: Iterable[tuple[str, str]] = ()) -> str:
    pairs = [*labels, *extra]
    if not pairs:
        return ""
    return "{" + ",".join(f'{name}="{_escape(value)}"' for name, value in pairs) + "}"


def _format_number(value: float) -> str:
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return repr(float(value)) if not float(value).is_integer() else str(int(value))


class Counter:
    def __init__(self, name: str, help_text: str) -> None:
        self.name = name
        self.help = help_text
        self._values: dict[Labels, float] = {}
        self._lock = threading.Lock()

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = _labels(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        with self._lock:
            return self._values.get(_labels(labels), 0.0)

    def render(self) -> list[str]:
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} counter"]
        with self._lock:
            items = sorted(self._values.items())
        lines.extend(
            f"{self.name}{_format_labels(labels)} {_format_number(value)}"
            for labels, value in items
        )
        return lines


class Histogram:
    def __init__(
        self, name: str, help_text: str, buckets: tuple[float, ...] = DURATION_BUCKETS
    ) -> None:
        self.name = name
        self.help = help_text
        self._buckets = tuple(sorted(buckets))
        self._series: dict[Labels, tuple[list[int], float, int]] = {}
        self._lock = threading.Lock()

    def observe(self, value: float, **labels: str) -> None:
        key = _labels(labels)
        with self._lock:
            counts, total, count = self._series.get(key, ([0] * len(self._buckets), 0.0, 0))
            for index, bound in enumerate(self._buckets):
                if value <= bound:
                    counts[index] += 1
            self._series[key] = (counts, total + value, count + 1)

    def count(self, **labels: str) -> int:
        with self._lock:
            series = self._series.get(_labels(labels))
        return series[2] if series else 0

    def render(self) -> list[str]:
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} histogram"]
        with self._lock:
            items = sorted(
                (labels, (list(counts), total, count))
                for labels, (counts, total, count) in self._series.items()
            )
        for labels, (counts, total, count) in items:
            for bound, cumulative in zip(self._buckets, counts, strict=True):
                bucket = _format_labels(labels, (("le", _format_number(bound)),))
                lines.append(f"{self.name}_bucket{bucket} {cumulative}")
            lines.append(f"{self.name}_bucket{_format_labels(labels, (('le', '+Inf'),))} {count}")
            lines.append(f"{self.name}_sum{_format_labels(labels)} {_format_number(total)}")
            lines.append(f"{self.name}_count{_format_labels(labels)} {count}")
        return lines


RUNS_FINISHED = Counter(
    "accelerator_runs_finished_total", "Assessment runs that reached a terminal state."
)
RUN_FAILURES = Counter(
    "accelerator_run_failures_total", "Run, item, and generation job failures by reason."
)
RUN_DURATION = Histogram(
    "accelerator_run_duration_seconds", "Wall-clock duration of finished assessment runs."
)
GENERATION_JOBS_FINISHED = Counter(
    "accelerator_generation_jobs_finished_total",
    "Generation jobs that reached a terminal state.",
)
REJECTED_SUBMISSIONS = Counter(
    "accelerator_rejected_submissions_total",
    "Run or job submissions refused by queue or disk limits.",
)

_REGISTRY: tuple[Counter | Histogram, ...] = (
    RUNS_FINISHED,
    RUN_FAILURES,
    RUN_DURATION,
    GENERATION_JOBS_FINISHED,
    REJECTED_SUBMISSIONS,
)


Gauges = Mapping[str, tuple[str, Mapping[Labels, float]]]


def render_prometheus(gauges: Gauges | None = None) -> str:
    """Render all registered metrics plus scrape-time gauges ``{name: (help, values)}``."""
    lines: list[str] = []
    for name, (help_text, values) in sorted((gauges or {}).items()):
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} gauge"))
        lines.extend(
            f"{name}{_format_labels(labels)} {_format_number(value)}"
            for labels, value in sorted(values.items())
        )
    for metric in _REGISTRY:
        lines.extend(metric.render())
    return "\n".join(lines) + "\n"
