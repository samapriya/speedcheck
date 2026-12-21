"""Threshold checks for scripts and monitoring (exit code 3 on a breach).

With several providers, download, upload and latency are judged on the
median of the successful results (the same summary the table shows), so one
outlier provider does not trip an alert. RPM is judged on the lowest RPM.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass

from .models import SpeedResult


@dataclass(frozen=True, slots=True)
class Thresholds:
    min_download_mbps: float | None = None
    min_upload_mbps: float | None = None
    max_latency_ms: float | None = None
    min_rpm: float | None = None

    @property
    def any(self) -> bool:
        return any(
            v is not None
            for v in (
                self.min_download_mbps,
                self.min_upload_mbps,
                self.max_latency_ms,
                self.min_rpm,
            )
        )


@dataclass(frozen=True, slots=True)
class Breach:
    rule: str  # "min_download_mbps", ...
    value: float
    limit: float

    def describe(self) -> str:
        labels = {
            "min_download_mbps": ("download", "Mbps", "below"),
            "min_upload_mbps": ("upload", "Mbps", "below"),
            "max_latency_ms": ("idle latency", "ms", "above"),
            "min_rpm": ("responsiveness", "RPM", "below"),
        }
        what, unit, side = labels[self.rule]
        return f"{what} {self.value:g} {unit} is {side} the limit of {self.limit:g} {unit}"


def _median(results: Sequence[SpeedResult], field: str) -> float | None:
    values = [v for r in results if r.status == "ok" and (v := getattr(r, field)) is not None]
    return statistics.median(values) if values else None


def evaluate(results: Sequence[SpeedResult], limits: Thresholds) -> list[Breach]:
    breaches: list[Breach] = []
    down = _median(results, "download_mbps")
    if (
        limits.min_download_mbps is not None
        and down is not None
        and down < limits.min_download_mbps
    ):
        breaches.append(Breach("min_download_mbps", round(down, 2), limits.min_download_mbps))
    up = _median(results, "upload_mbps")
    if limits.min_upload_mbps is not None and up is not None and up < limits.min_upload_mbps:
        breaches.append(Breach("min_upload_mbps", round(up, 2), limits.min_upload_mbps))
    lat = _median(results, "latency_idle_ms")
    if limits.max_latency_ms is not None and lat is not None and lat > limits.max_latency_ms:
        breaches.append(Breach("max_latency_ms", round(lat, 2), limits.max_latency_ms))
    rpms = [r.rpm for r in results if r.rpm is not None and r.status != "error"]
    if limits.min_rpm is not None and rpms and min(rpms) < limits.min_rpm:
        breaches.append(Breach("min_rpm", float(min(rpms)), limits.min_rpm))
    return breaches
