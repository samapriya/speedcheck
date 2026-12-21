"""Local history of results in SQLite.

Location: ``platformdirs.user_data_dir("speedcheck")/history.sqlite3``, or
``SPEEDCHECK_DATA_DIR`` when set. Write-ahead logging lets ``monitor`` and an
interactive ``run`` share the file. Migrations are numbered functions applied
in order when the store is opened.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import SpeedResult

COLUMNS = (
    "download_mbps",
    "upload_mbps",
    "latency_idle_ms",
    "jitter_ms",
    "latency_loaded_down_ms",
    "latency_loaded_up_ms",
    "latency_loaded_p95_ms",
    "latency_gateway_ms",
    "rpm",
    "packet_loss_pct",
    "tcp_retransmit_pct",
    "bytes_sent",
    "bytes_received",
    "duration_s",
)


def data_dir() -> Path:
    override = os.environ.get("SPEEDCHECK_DATA_DIR")
    if override:
        return Path(override)
    from platformdirs import user_data_dir

    return Path(user_data_dir("speedcheck", appauthor=False))


def default_path() -> Path:
    return data_dir() / "history.sqlite3"


def _m1(db: sqlite3.Connection) -> None:
    db.executescript(
        f"""
        CREATE TABLE results (
            id INTEGER PRIMARY KEY,
            run_id TEXT NOT NULL,
            ts_utc TEXT NOT NULL,
            provider TEXT NOT NULL,
            status TEXT NOT NULL,
            {", ".join(f"{c} REAL" for c in COLUMNS)},
            method_name TEXT NOT NULL,
            interface_type TEXT,
            ip_version INTEGER,
            result_json TEXT NOT NULL
        );
        CREATE INDEX results_ts ON results (ts_utc);
        CREATE INDEX results_provider_ts ON results (provider, ts_utc);
        CREATE TABLE probes (
            ts_utc TEXT NOT NULL,
            target TEXT NOT NULL,
            rtt_ms REAL,
            PRIMARY KEY (ts_utc, target)
        );
        """
    )


MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [_m1]


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class Row:
    ts_utc: str
    provider: str
    status: str
    values: dict[str, float | None]
    method_name: str
    result: dict[str, Any]
    run_id: str = ""


class History:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self._migrate()

    def __enter__(self) -> History:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    @property
    def schema_version(self) -> int:
        return int(self.db.execute("PRAGMA user_version").fetchone()[0])

    def _migrate(self) -> None:
        current = self.schema_version
        for number, migration in enumerate(MIGRATIONS, start=1):
            if number > current:
                with self.db:
                    migration(self.db)
                    self.db.execute(f"PRAGMA user_version = {number}")

    # --- writing ---------------------------------------------------------------------

    def add(self, results: Iterable[SpeedResult], run_id: str | None = None) -> str:
        run_id = run_id or uuid.uuid4().hex
        rows = []
        for r in results:
            data = r.to_dict()
            rows.append(
                (
                    run_id,
                    _iso(r.timestamp),
                    r.provider,
                    r.status,
                    *[data[c] for c in COLUMNS],
                    r.method.name,
                    r.client.interface_type if r.client else None,
                    r.client.ip_version if r.client else None,
                    json.dumps(data),
                )
            )
        placeholders = ", ".join("?" for _ in range(len(COLUMNS) + 8))
        with self.db:
            self.db.executemany(
                f"INSERT INTO results (run_id, ts_utc, provider, status, {', '.join(COLUMNS)}, "
                f"method_name, interface_type, ip_version, result_json) VALUES ({placeholders})",
                rows,
            )
        return run_id

    def add_probe(self, target: str, rtt_ms: float | None, ts: datetime | None = None) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO probes (ts_utc, target, rtt_ms) VALUES (?, ?, ?)",
                (_iso(ts or datetime.now(UTC)), target, rtt_ms),
            )

    def prune_probes(self, older_than_days: int = 30) -> int:
        cutoff = _iso(datetime.now(UTC) - timedelta(days=older_than_days))
        with self.db:
            return self.db.execute("DELETE FROM probes WHERE ts_utc < ?", (cutoff,)).rowcount

    # --- reading ---------------------------------------------------------------------

    def rows(
        self,
        *,
        last: int | None = None,
        since: datetime | None = None,
        providers: Sequence[str] | None = None,
    ) -> list[Row]:
        sql = f"SELECT ts_utc, provider, status, {', '.join(COLUMNS)}, method_name, result_json, run_id FROM results"
        where: list[str] = []
        params: list[Any] = []
        if since:
            where.append("ts_utc >= ?")
            params.append(_iso(since))
        if providers:
            where.append(f"provider IN ({', '.join('?' for _ in providers)})")
            params.extend(providers)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ts_utc DESC, id DESC"
        if last:
            sql += " LIMIT ?"
            params.append(last)
        out = []
        for rec in self.db.execute(sql, params):
            values = dict(zip(COLUMNS, rec[3 : 3 + len(COLUMNS)], strict=True))
            out.append(
                Row(
                    rec[0],
                    rec[1],
                    rec[2],
                    values,
                    rec[3 + len(COLUMNS)],
                    json.loads(rec[-2]),
                    rec[-1],
                )
            )
        out.reverse()  # oldest first
        return out

    def probes(self, since: datetime | None = None) -> list[tuple[str, str, float | None]]:
        sql = "SELECT ts_utc, target, rtt_ms FROM probes"
        params: list[Any] = []
        if since:
            sql += " WHERE ts_utc >= ?"
            params.append(_iso(since))
        return list(self.db.execute(sql + " ORDER BY ts_utc", params))


SPARK = "▁▂▃▄▅▆▇█"


def sparkline(values: Sequence[float | None], *, ascii_only: bool = False) -> str:
    """Unicode block sparkline; gaps for missing values."""
    chars = "_.-~=*#@" if ascii_only else SPARK
    present = [v for v in values if v is not None]
    if not present:
        return ""
    lo, hi = min(present), max(present)
    span = hi - lo or 1.0
    return "".join(
        " "
        if v is None
        else chars[min(len(chars) - 1, int((v - lo) / span * (len(chars) - 1) + 0.5))]
        for v in values
    )


def parse_since(text: str) -> datetime:
    """``2026-12-01``, an ISO timestamp, or a relative ``7d`` / ``12h`` / ``30m``."""
    text = text.strip()
    units = {"d": "days", "h": "hours", "m": "minutes"}
    if text[:-1].isdigit() and text[-1:] in units:
        return datetime.now(UTC) - timedelta(**{units[text[-1]]: int(text[:-1])})
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
