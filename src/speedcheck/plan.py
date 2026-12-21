"""Your ISP plan (advertised speeds) and how much of it history shows you get."""

from __future__ import annotations

import json
import re
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .history import Row, data_dir

_PLAN_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*$")

# Local-time buckets; evening is when residential networks are busiest.
BUCKETS = (("night", 0, 6), ("morning", 6, 12), ("afternoon", 12, 18), ("evening", 18, 24))


@dataclass(frozen=True, slots=True)
class Plan:
    download_mbps: float
    upload_mbps: float

    def __str__(self) -> str:
        return f"{self.download_mbps:g}/{self.upload_mbps:g} Mbps"


def parse_plan(text: str) -> Plan:
    match = _PLAN_RE.match(text)
    if not match:
        raise ValueError(f"expected DOWN/UP in Mbps, for example 500/50, not {text!r}")
    return Plan(float(match.group(1)), float(match.group(2)))


def plan_path() -> Path:
    return data_dir() / "plan.json"


def load_plan(path: Path | None = None) -> Plan | None:
    path = path or plan_path()
    try:
        data = json.loads(path.read_text())
        return Plan(float(data["download_mbps"]), float(data["upload_mbps"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_plan(plan: Plan, path: Path | None = None) -> Path:
    path = path or plan_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"download_mbps": plan.download_mbps, "upload_mbps": plan.upload_mbps})
    )
    return path


def _bucket(ts_utc: str) -> str:
    hour = datetime.fromisoformat(ts_utc.replace("Z", "+00:00")).astimezone().hour
    return next(name for name, lo, hi in BUCKETS if lo <= hour < hi)


def delivery(rows: Sequence[Row], plan: Plan) -> dict[str, dict[str, float | int | None]]:
    """Median share of the plan delivered, overall and per time of day.

    Uses the best download of each run (several providers in one run are one
    observation), because the question is what the line can deliver.
    """
    by_run: dict[str, tuple[str, float, float | None]] = {}
    for row in rows:
        down, up = row.values.get("download_mbps"), row.values.get("upload_mbps")
        if row.status == "error" or down is None:
            continue
        key = row.result.get("timestamp", row.ts_utc)[:16]  # same minute = same run
        prev = by_run.get(key)
        if prev is None or down > prev[1]:
            by_run[key] = (row.ts_utc, down, up)

    def summarise(items: list[tuple[str, float, float | None]]) -> dict[str, float | int | None]:
        downs = [d / plan.download_mbps * 100 for _, d, _ in items]
        ups = [u / plan.upload_mbps * 100 for _, _, u in items if u is not None]
        return {
            "runs": len(items),
            "download_pct": round(statistics.median(downs), 1) if downs else None,
            "upload_pct": round(statistics.median(ups), 1) if ups else None,
        }

    runs = list(by_run.values())
    out = {"overall": summarise(runs)}
    for name, _, _ in BUCKETS:
        bucket = [r for r in runs if _bucket(r[0]) == name]
        if bucket:
            out[name] = summarise(bucket)
    return out
