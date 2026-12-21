"""Renderers. Only the CLI calls these; providers never print."""

from __future__ import annotations

import csv
import io
import json
import statistics
from collections.abc import Sequence
from typing import Any

from .models import SCHEMA_VERSION, SpeedResult

CSV_FIELDS = (
    "timestamp",
    "provider",
    "status",
    "download_mbps",
    "upload_mbps",
    "latency_idle_ms",
    "jitter_ms",
    "latency_loaded_down_ms",
    "latency_loaded_up_ms",
    "tcp_retransmit_pct",
    "packet_loss_pct",
    "rpm",
    "bytes_sent",
    "bytes_received",
    "duration_s",
    "method",
    "server",
    "error",
)


def summary(results: Sequence[SpeedResult]) -> dict[str, dict[str, Any]]:
    """Median, min and max per metric across ``ok`` results (never a mean), plus capacity."""
    out: dict[str, dict[str, Any]] = {}
    ok = [r for r in results if r.status == "ok"]
    for key in ("download_mbps", "upload_mbps", "latency_idle_ms"):
        values = [v for r in ok if (v := getattr(r, key)) is not None]
        out[key] = {
            "median": round(statistics.median(values), 2) if values else None,
            "min": min(values) if values else None,
            "max": max(values) if values else None,
            "n": len(values),
        }
    from .aggregate import capacity

    out["capacity"] = capacity(results)
    return out


def repeat_line(results: Sequence[SpeedResult]) -> str | None:
    """'Repeated 3x: cloudflare down 470-495, up 52-56; ...' when runs were repeated."""
    from .aggregate import spread

    parts = []
    runs = 0
    for r in results:
        repeat = r.raw.get("repeat") if isinstance(r.raw, dict) else None
        if not repeat:
            continue
        runs = max(runs, repeat["runs"])
        ranges = []
        for name, label in (("download_mbps", "down"), ("upload_mbps", "up")):
            span = spread(r, name)
            if span:
                ranges.append(f"{label} {span[0]:,.0f}-{span[1]:,.0f}")
        failed = repeat["runs"] - repeat["succeeded"]
        if failed:
            ranges.append(f"{failed} failed")
        if ranges:
            parts.append(f"{r.provider} {', '.join(ranges)}")
    return f"Repeated {runs}x (medians shown; range): " + "; ".join(parts) if parts else None


def scores_dict(results: Sequence[SpeedResult]) -> dict[str, dict[str, Any]]:
    from .scores import load_profiles, score

    out = {}
    for profile in load_profiles():
        s = score(results, profile)
        out[s.profile] = {"score": s.score, "label": s.label, "limited_by": s.limiting}
    return out


def scores_line(results: Sequence[SpeedResult]) -> str | None:
    parts = []
    for name, s in scores_dict(results).items():
        if s["score"] is None:
            continue
        why = f", limited by {s['limited_by'].split(' (')[0]}" if s["score"] < 90 else ""
        parts.append(f"{name.replace('_', ' ')} {s['label']} ({s['score']:g}{why})")
    return ("Good for: " + "; ".join(parts)) if parts else None


def to_json(
    results: Sequence[SpeedResult], findings: Sequence[Any] = (), *, wrap: bool = False
) -> str:
    """One object for one result; ``{"results": [...], "summary": {...}}`` for several."""
    if len(results) == 1 and not wrap:
        return results[0].to_json(indent=2)
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "results": [r.to_dict() for r in results],
        "summary": summary(results),
        "scores": scores_dict(results),
        "diagnosis": [f.to_dict() for f in findings],
    }
    return json.dumps(payload, indent=2)


def connection_line(connection: Any, gw_addr: str | None, gw_ms: float | None) -> str | None:
    """One line describing the local link: kind, adapter, link rate, signal, router."""
    parts = []
    if connection is not None and connection.kind:
        label = {"wifi": "Wi-Fi", "ethernet": "Ethernet", "vpn": "VPN", "cellular": "Cellular"}.get(
            connection.kind, connection.kind
        )
        details = [d for d in (connection.wifi_standard, connection.wifi_band) if d]
        if connection.link_rate_mbps:
            details.append(f"link {connection.link_rate_mbps:g} Mbps")
        if connection.wifi_rssi_dbm is not None:
            details.append(f"signal {connection.wifi_rssi_dbm} dBm")
        elif connection.wifi_signal_pct is not None:
            details.append(f"signal {connection.wifi_signal_pct}%")
        parts.append(f"{label}" + (f" ({', '.join(details)})" if details else ""))
    if gw_ms is not None:
        parts.append(f"router {gw_addr}: {gw_ms:g} ms" if gw_addr else f"router: {gw_ms:g} ms")
    return ("Connection: " + "; ".join(parts)) if parts else None


def to_csv(results: Sequence[SpeedResult], *, header: bool = True) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS, lineterminator="\n")
    if header:
        writer.writeheader()
    for r in results:
        row = {k: getattr(r, k, None) for k in CSV_FIELDS}
        row["timestamp"] = r.to_dict()["timestamp"]
        row["method"] = r.method.name
        row["server"] = (r.server.name or r.server.host) if r.server else None
        row["error"] = f"{r.error.code}: {r.error.message}" if r.error else None
        writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
    return buf.getvalue()


METRIC_FIELDS: dict[str, str] = {
    "download_mbps": "Download throughput in megabits per second",
    "upload_mbps": "Upload throughput in megabits per second",
    "latency_idle_ms": "Idle latency in milliseconds",
    "jitter_ms": "Idle jitter in milliseconds",
    "latency_loaded_down_ms": "Median latency while downloading, milliseconds",
    "latency_loaded_up_ms": "Median latency while uploading, milliseconds",
    "latency_loaded_p95_ms": "95th percentile latency under load (worse direction), milliseconds",
    "latency_gateway_ms": "Median ping to the default gateway, milliseconds",
    "rpm": "Responsiveness in round trips per minute",
    "packet_loss_pct": "Packet loss in percent",
    "tcp_retransmit_pct": "TCP retransmitted bytes as a percentage of bytes sent",
    "bytes_sent": "Bytes sent during the test",
    "bytes_received": "Bytes received during the test",
    "duration_s": "Test duration in seconds",
}


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def to_prometheus(results: Sequence[SpeedResult]) -> str:
    """Prometheus text exposition format, one gauge per field, labelled by provider."""
    lines: list[str] = []
    for name, help_text in METRIC_FIELDS.items():
        samples = [(r.provider, getattr(r, name)) for r in results if getattr(r, name) is not None]
        if not samples:
            continue
        metric = f"speedcheck_{name}"
        lines += [f"# HELP {metric} {help_text}", f"# TYPE {metric} gauge"]
        lines += [f'{metric}{{provider="{_label(p)}"}} {v:g}' for p, v in samples]
    lines += [
        "# HELP speedcheck_up 1 if the provider's last test succeeded, else 0",
        "# TYPE speedcheck_up gauge",
    ]
    lines += [
        f'speedcheck_up{{provider="{_label(r.provider)}"}} {int(r.status != "error")}'
        for r in results
    ]
    lines += [
        "# HELP speedcheck_last_test_timestamp_seconds Start of the provider's last test",
        "# TYPE speedcheck_last_test_timestamp_seconds gauge",
    ]
    lines += [
        f'speedcheck_last_test_timestamp_seconds{{provider="{_label(r.provider)}"}} '
        f"{r.timestamp.timestamp():.3f}"
        for r in results
    ]
    return "\n".join(lines) + "\n"


def _influx_escape(value: str) -> str:
    return value.replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ ")


def to_influx(results: Sequence[SpeedResult]) -> str:
    """InfluxDB line protocol: measurement ``speedcheck``, tags provider and status."""
    lines = []
    for r in results:
        fields = [f"{k}={getattr(r, k):g}" for k in METRIC_FIELDS if getattr(r, k) is not None]
        tags = f"provider={_influx_escape(r.provider)},status={r.status}"
        lines.append(f"speedcheck,{tags} {','.join(fields)} {int(r.timestamp.timestamp() * 1e9)}")
    return "\n".join(lines)


def _fmt(value: float | None, digits: int = 1) -> str:
    return "-" if value is None else f"{value:,.{digits}f}"


def can_encode_box_drawing(encoding: str | None) -> bool:
    """False for code pages such as cp1252 (Windows output redirected to a file)."""
    try:
        "┌─┐│".encode(encoding or "ascii")
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def table(
    results: Sequence[SpeedResult], *, width: int | None = None, ascii_only: bool = False
) -> str:
    """Comparison table as plain text. ``ascii_only`` avoids box-drawing characters."""
    from rich import box
    from rich.console import Console
    from rich.table import Table

    t = Table(
        title=None,
        show_lines=False,
        header_style="bold",
        box=box.ASCII if ascii_only else box.SQUARE,
    )
    t.add_column("Provider")
    t.add_column("Method")
    t.add_column("Down\nMbps", justify="right")
    t.add_column("Up\nMbps", justify="right")
    t.add_column("Idle\nms", justify="right")
    t.add_column("Jitter\nms", justify="right")
    t.add_column("Loaded\nms", justify="right")
    t.add_column("RPM", justify="right")
    t.add_column("Status")
    for r in results:
        status = r.status if not r.error else f"{r.status}: {r.error.code}"
        loaded = [v for v in (r.latency_loaded_down_ms, r.latency_loaded_up_ms) if v is not None]
        rpm = "-" if r.rpm is None else f"{r.rpm:,} {r.responsiveness_class or ''}".strip()
        t.add_row(
            r.provider,
            r.method.name if r.method.name != "unknown" else "-",
            _fmt(r.download_mbps),
            _fmt(r.upload_mbps),
            _fmt(r.latency_idle_ms),
            _fmt(r.jitter_ms),
            _fmt(max(loaded) if loaded else None),
            rpm,
            status,
        )
    ok = [r for r in results if r.status == "ok"]
    if len(ok) > 1:
        s = summary(results)
        t.add_section()
        t.add_row(
            "median",
            "",
            _fmt(s["download_mbps"]["median"]),
            _fmt(s["upload_mbps"]["median"]),
            _fmt(s["latency_idle_ms"]["median"]),
            "",
            "",
            "",
            "",
        )
        t.add_row(
            "spread",
            "min to max",
            f"{_fmt(s['download_mbps']['min'], 0)}-{_fmt(s['download_mbps']['max'], 0)}",
            f"{_fmt(s['upload_mbps']['min'], 0)}-{_fmt(s['upload_mbps']['max'], 0)}",
            "",
            "",
            "",
            "",
            "",
        )
        cap = s["capacity"]
        if cap.get("download_mbps") is not None:
            t.add_row(
                "capacity",
                f"best median ({cap.get('download_from')})",
                _fmt(cap.get("download_mbps")),
                _fmt(cap.get("upload_mbps")),
                "",
                "",
                "",
                "",
                "",
            )
    console = Console(file=io.StringIO(), width=width or 120, force_terminal=False)
    console.print(t)
    lines = [console.file.getvalue().rstrip()]  # type: ignore[attr-defined]
    repeated = repeat_line(results)
    if repeated:
        lines.append(repeated)
    good_for = scores_line(results)
    if good_for:
        lines.append(good_for)
    lines.append(
        "Loaded = latency while the line is busy (worse direction). "
        "Why numbers differ: speedcheck list --methods"
    )
    for r in results:
        if r.error:
            lines.append(f"{r.provider}: {r.error.message}")
    return "\n".join(lines)
