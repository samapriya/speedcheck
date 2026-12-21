"""Combine repeated runs, and estimate the line's capacity.

``--repeat N`` runs each provider N times; ``combine()`` turns one provider's
runs into a single result whose numeric fields are medians, with every
individual value kept in ``raw["repeat"]`` so the range stays visible.

``capacity()`` is the headline "what can this line carry": the best
per-provider median. Any provider that sustains a speed shows the line can
carry it; slower providers are usually limited by their server's distance or
their method (one connection, far server), not by the line. Medians (rather
than a single best sample) keep one lucky burst from setting the headline.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from typing import Any

from .models import SpeedResult

NUMERIC_FIELDS = (
    "download_mbps",
    "upload_mbps",
    "latency_idle_ms",
    "jitter_ms",
    "latency_loaded_down_ms",
    "latency_loaded_up_ms",
    "latency_loaded_p95_ms",
    "latency_gateway_ms",
    "packet_loss_pct",
    "tcp_retransmit_pct",
)


def _median(values: Sequence[float]) -> float | None:
    return round(statistics.median(values), 2) if values else None


def combine(runs: Sequence[SpeedResult]) -> SpeedResult:
    """Median of a provider's repeated runs. A single run is returned unchanged."""
    if not runs:
        raise ValueError("nothing to combine")
    if len(runs) == 1:
        return runs[0]
    ok = [r for r in runs if r.status != "error"]
    if not ok:
        last = runs[-1]
        return last.replace(raw={**last.raw, "repeat": {"runs": len(runs), "succeeded": 0}})
    base = ok[-1]
    changes: dict[str, Any] = {}
    repeat: dict[str, Any] = {"runs": len(runs), "succeeded": len(ok)}
    for name in NUMERIC_FIELDS:
        values = [v for r in ok if (v := getattr(r, name)) is not None]
        changes[name] = _median(values)
        if values and name in ("download_mbps", "upload_mbps", "latency_idle_ms"):
            repeat[name] = values
    rpms = [r.rpm for r in ok if r.rpm is not None]
    if rpms:
        changes["rpm"] = round(statistics.median(rpms))
    changes["bytes_sent"] = sum(r.bytes_sent for r in runs)
    changes["bytes_received"] = sum(r.bytes_received for r in runs)
    changes["duration_s"] = round(sum(r.duration_s for r in runs), 3)
    changes["timestamp"] = runs[0].timestamp
    status = "ok" if len(ok) == len(runs) else "partial"
    changes["status"] = status
    changes["error"] = None if status == "ok" else next(r.error for r in runs if r.error)
    changes["raw"] = {**base.raw, "repeat": repeat}
    return base.replace(**changes)


def combine_all(results: Sequence[SpeedResult]) -> list[SpeedResult]:
    """Group by provider (keeping first-seen order) and combine each group."""
    groups: dict[str, list[SpeedResult]] = {}
    for r in results:
        groups.setdefault(r.provider, []).append(r)
    return [combine(g) for g in groups.values()]


def spread(result: SpeedResult, name: str) -> tuple[float, float] | None:
    values = (result.raw.get("repeat") or {}).get(name)
    return (min(values), max(values)) if values and len(values) > 1 else None


def capacity(results: Sequence[SpeedResult]) -> dict[str, Any]:
    """Best per-provider (median) download and upload, and which provider showed it."""
    ok = [r for r in results if r.status != "error"]
    out: dict[str, Any] = {}
    for name in ("download_mbps", "upload_mbps"):
        candidates = [(getattr(r, name), r.provider) for r in ok if getattr(r, name) is not None]
        if candidates:
            value, provider = max(candidates)
            out[name] = value
            out[f"{name.split('_')[0]}_from"] = provider
    return out
