"""Plain-language diagnosis: what limits this connection, and where.

Each rule looks at numbers speedcheck already measured (results, connection
context, router latency, your plan, your own history) and, when it fires,
says what it saw, what it probably means, and what to try. Rules stay
conservative: a finding names its evidence, so a reader can disagree.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from .models import ConnectionInfo, SpeedResult

Severity = Literal["problem", "warning", "note"]

# Wi-Fi rarely delivers more than this share of its negotiated link rate as
# TCP throughput (protocol overhead, half-duplex air time, retries).
WIFI_EFFICIENCY = 0.65
BLOAT_WARN_MS = 30.0
BLOAT_PROBLEM_MS = 100.0
BASELINE_MIN_RUNS = 3
BASELINE_CHANGE = 0.15


@dataclass(frozen=True, slots=True)
class Finding:
    severity: Severity
    title: str
    evidence: str
    advice: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return asdict(self)

    def render(self) -> str:
        label = {"problem": "Problem", "warning": "Warning", "note": "Note"}[self.severity]
        text = f"{label}: {self.title}. {self.evidence}"
        return text + (f" {self.advice}" if self.advice else "")


def _ok(results: Sequence[SpeedResult]) -> list[SpeedResult]:
    return [r for r in results if r.status != "error"]


def _median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None


def wifi_findings(
    results: Sequence[SpeedResult], conn: ConnectionInfo | None, plan_down: float | None
) -> list[Finding]:
    if conn is None or conn.kind != "wifi":
        return []
    out: list[Finding] = []
    downs = [r.download_mbps for r in _ok(results) if r.download_mbps is not None]
    best = max(downs) if downs else None
    if conn.link_rate_mbps:
        usable = conn.link_rate_mbps * WIFI_EFFICIENCY
        near_ceiling = best is not None and best >= 0.85 * usable
        plan_above = plan_down is not None and plan_down > usable
        if near_ceiling or plan_above:
            evidence = (
                f"Your Wi-Fi link runs at {conn.link_rate_mbps:g} Mbps, which usually carries about "
                f"{usable:,.0f} Mbps of real traffic"
            )
            if best is not None:
                evidence += f"; the best test reached {best:,.0f} Mbps"
            if plan_above:
                evidence += f", and your plan is {plan_down:g} Mbps"
            out.append(
                Finding(
                    "warning",
                    "Wi-Fi is likely the bottleneck",
                    evidence + ".",
                    "A cable, or a spot closer to the router, would show the line's real capacity.",
                )
            )
    weak = (conn.wifi_rssi_dbm is not None and conn.wifi_rssi_dbm <= -70) or (
        conn.wifi_signal_pct is not None and conn.wifi_signal_pct < 50
    )
    if weak:
        signal = (
            f"{conn.wifi_rssi_dbm} dBm"
            if conn.wifi_rssi_dbm is not None
            else f"{conn.wifi_signal_pct}%"
        )
        out.append(
            Finding(
                "warning",
                "Weak Wi-Fi signal",
                f"Signal is {signal}{f' on {conn.wifi_band}' if conn.wifi_band else ''}.",
                "Move closer to the router or remove obstacles; 5 or 6 GHz is faster but shorter-range.",
            )
        )
    return out


def router_findings(gateway_ms: float | None, conn: ConnectionInfo | None) -> list[Finding]:
    if gateway_ms is None:
        return []
    wired = conn is not None and conn.kind == "ethernet"
    if wired and gateway_ms >= 5:
        return [
            Finding(
                "warning",
                "Your router is slow to answer over a cable",
                f"It replies in {gateway_ms:g} ms; over a cable that is usually under 2 ms.",
                "The router may be overloaded; restarting it or checking for busy devices can help.",
            )
        ]
    if not wired and gateway_ms >= 10:
        return [
            Finding(
                "note",
                "Wi-Fi adds latency before your traffic reaches the internet",
                f"Your router replies in {gateway_ms:g} ms (over a cable it is usually under 2 ms).",
            )
        ]
    return []


def bufferbloat_findings(results: Sequence[SpeedResult]) -> list[Finding]:
    worst: tuple[float, str, str] | None = None
    for r in _ok(results):
        if r.latency_idle_ms is None:
            continue
        for direction, loaded in (
            ("download", r.latency_loaded_down_ms),
            ("upload", r.latency_loaded_up_ms),
        ):
            if loaded is None:
                continue
            rise = loaded - r.latency_idle_ms
            if worst is None or rise > worst[0]:
                worst = (rise, direction, r.provider)
    if worst is None or worst[0] < BLOAT_WARN_MS:
        return []
    rise, direction, provider = worst
    severity: Severity = "problem" if rise >= BLOAT_PROBLEM_MS else "warning"
    return [
        Finding(
            severity,
            f"Bufferbloat while {'downloading' if direction == 'download' else 'uploading'}",
            f"Latency rises by {rise:,.0f} ms when the line is busy ({provider}, {direction}); "
            "calls and games stutter when someone else is uploading or downloading.",
            "Turn on SQM / Smart Queue (fq_codel or CAKE) on your router, set a little below your "
            "measured speeds.",
        )
    ]


def plan_findings(
    results: Sequence[SpeedResult], plan_down: float | None, conn: ConnectionInfo | None
) -> list[Finding]:
    if not plan_down:
        return []
    downs = [r.download_mbps for r in _ok(results) if r.download_mbps is not None]
    if not downs:
        return []
    share = statistics.median(downs) / plan_down
    if share >= 0.8:
        return []
    cause = ""
    if (
        conn
        and conn.kind == "wifi"
        and conn.link_rate_mbps
        and conn.link_rate_mbps * WIFI_EFFICIENCY < plan_down
    ):
        cause = " Your Wi-Fi link alone cannot carry the full plan, so test over a cable before blaming the ISP."
    return [
        Finding(
            "warning",
            f"You are getting {share:.0%} of your plan",
            f"Median download {statistics.median(downs):,.0f} Mbps against a {plan_down:g} Mbps plan.{cause}",
        )
    ]


def spread_findings(results: Sequence[SpeedResult]) -> list[Finding]:
    downs = {r.provider: r.download_mbps for r in _ok(results) if r.download_mbps}
    if len(downs) < 2:
        return []
    low, high = min(downs.values()), max(downs.values())
    if high / low < 1.8:
        return []
    slowest = min(downs, key=lambda k: downs[k])
    return [
        Finding(
            "note",
            "Providers disagree a lot",
            f"Download ranges from {low:,.0f} to {high:,.0f} Mbps (lowest: {slowest}). "
            "Single-connection tests are hit hardest by brief stalls, which are common on Wi-Fi.",
            "Trust the median, and rerun before drawing conclusions.",
        )
    ]


def other_findings(results: Sequence[SpeedResult], conn: ConnectionInfo | None) -> list[Finding]:
    out: list[Finding] = []
    if conn is not None and conn.kind == "vpn":
        out.append(
            Finding(
                "note",
                "Tests ran through a VPN",
                f"Traffic left through {conn.adapter or conn.interface}; the numbers describe the VPN "
                "path, not your ISP alone.",
            )
        )
    idle = _median([r.latency_idle_ms for r in _ok(results) if r.latency_idle_ms is not None])
    if idle is not None and idle > 60:
        out.append(
            Finding(
                "warning",
                "High latency even on an idle line",
                f"Median idle latency is {idle:,.0f} ms; under 30 ms is typical for cable and fibre.",
            )
        )
    loss = [r.packet_loss_pct for r in _ok(results) if r.packet_loss_pct is not None]
    if loss and max(loss) >= 1:
        out.append(
            Finding(
                "problem",
                "Packet loss",
                f"{max(loss):g}% of packets were lost; above 1% hurts calls and games noticeably.",
            )
        )
    return out


def baseline_findings(results: Sequence[SpeedResult], history: Sequence[dict]) -> list[Finding]:
    """Compare with the same provider at the same time of day over the last 30 days."""
    from .plan import _bucket

    now = datetime.now(UTC)
    out: list[Finding] = []
    for r in _ok(results):
        if r.download_mbps is None:
            continue
        bucket = _bucket(r.to_dict()["timestamp"])
        past = []
        for d in history:
            if (
                d.get("provider") != r.provider
                or d.get("status") == "error"
                or not d.get("download_mbps")
            ):
                continue
            ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00"))
            if now - ts <= timedelta(days=30) and _bucket(d["timestamp"]) == bucket:
                past.append(d["download_mbps"])
        if len(past) < BASELINE_MIN_RUNS:
            continue
        usual = statistics.median(past)
        change = (r.download_mbps - usual) / usual
        if abs(change) >= BASELINE_CHANGE:
            out.append(
                Finding(
                    "warning" if change < 0 else "note",
                    f"{r.provider} download is {abs(change):.0%} {'below' if change < 0 else 'above'} your usual {bucket}",
                    f"{r.download_mbps:,.0f} Mbps now against a median of {usual:,.0f} Mbps over {len(past)} "
                    f"{bucket} runs in the last 30 days.",
                )
            )
    return out


def diagnose(
    results: Sequence[SpeedResult],
    *,
    connection: ConnectionInfo | None = None,
    gateway_ms: float | None = None,
    plan_down: float | None = None,
    history: Sequence[dict] = (),
) -> list[Finding]:
    findings = (
        bufferbloat_findings(results)
        + wifi_findings(results, connection, plan_down)
        + plan_findings(results, plan_down, connection)
        + router_findings(gateway_ms, connection)
        + other_findings(results, connection)
        + baseline_findings(results, history)
        + spread_findings(results)
    )
    order = {"problem": 0, "warning": 1, "note": 2}
    return sorted(findings, key=lambda f: order[f.severity])
