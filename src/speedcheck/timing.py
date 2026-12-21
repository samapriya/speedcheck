"""Shared measurement maths, so every provider computes the same way."""

from __future__ import annotations

import itertools
import math
import statistics
import time
from collections.abc import Sequence


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linear-interpolated percentile, ``q`` in [0, 1]. ``None`` for no data."""
    if not values:
        return None
    if not 0.0 <= q <= 1.0:
        raise ValueError("q must be between 0 and 1")
    data = sorted(values)
    pos = (len(data) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(data[lo])
    return data[lo] + (data[hi] - data[lo]) * (pos - lo)


def median(values: Sequence[float]) -> float | None:
    return float(statistics.median(values)) if values else None


def jitter(values: Sequence[float]) -> float | None:
    """Mean absolute difference between consecutive samples (Cloudflare's definition).

    Returns ``None`` with fewer than two samples; ``0.0`` is a valid result.
    """
    if len(values) < 2:
        return None
    return statistics.fmean(abs(b - a) for a, b in itertools.pairwise(values))


def trimmed_mean(values: Sequence[float], keep: float = 0.95) -> float | None:
    """Single-sided trimmed mean: drop the worst (largest) ``1 - keep`` share."""
    if not values:
        return None
    if not 0.0 < keep <= 1.0:
        raise ValueError("keep must be in (0, 1]")
    data = sorted(values)
    n = max(1, math.ceil(len(data) * keep))
    return statistics.fmean(data[:n])


def mbps(num_bytes: float, seconds: float) -> float | None:
    """Decimal megabits per second; ``None`` if the duration is not positive."""
    if seconds <= 0:
        return None
    return num_bytes * 8 / seconds / 1e6


def loaded_latency(
    idle_ms: float | None, down_ms: Sequence[float], up_ms: Sequence[float]
) -> dict[str, float | None]:
    """Latency-under-load fields shared by every HTTP provider.

    Two increase figures are kept because tools differ: median loaded minus
    idle median (Waveform-style), and 95th percentile loaded minus idle median
    (LibreQoS-style, more sensitive).
    """

    def r(value: float | None) -> float | None:
        return None if value is None else round(value, 2)

    down_med, up_med = median(down_ms), median(up_ms)
    p95s = [p for p in (percentile(down_ms, 0.95), percentile(up_ms, 0.95)) if p is not None]
    worst_p95 = max(p95s) if p95s else None
    worst_med = max((m for m in (down_med, up_med) if m is not None), default=None)
    return {
        "latency_loaded_down_ms": r(down_med),
        "latency_loaded_up_ms": r(up_med),
        "latency_loaded_p95_ms": r(worst_p95),
        "increase_median_ms": r(
            None if idle_ms is None or worst_med is None else worst_med - idle_ms
        ),
        "increase_p95_ms": r(None if idle_ms is None or worst_p95 is None else worst_p95 - idle_ms),
    }


class DataBudget:
    """Tracks bytes moved against an optional cap (``--max-data``)."""

    __slots__ = ("limit", "used")

    def __init__(self, limit_mb: float | None) -> None:
        self.limit = None if limit_mb is None else int(limit_mb * 1_000_000)
        self.used = 0

    def allows(self, num_bytes: int) -> bool:
        """True if moving ``num_bytes`` more stays within the cap."""
        return self.limit is None or self.used + num_bytes <= self.limit

    def add(self, num_bytes: int) -> None:
        self.used += num_bytes

    @property
    def exhausted(self) -> bool:
        return self.limit is not None and self.used >= self.limit


class Stopwatch:
    """``perf_counter`` based timer; wall-clock time is never used for intervals."""

    __slots__ = ("_start",)

    def __init__(self) -> None:
        self._start = time.perf_counter()

    @property
    def elapsed(self) -> float:
        return time.perf_counter() - self._start

    def restart(self) -> None:
        self._start = time.perf_counter()
