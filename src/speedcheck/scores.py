"""'Good for' scores (0-100) using the IETF Quality of Outcome method.

draft-ietf-ippm-qoo: each requirement has an optimal point (score 100) and an
unacceptable point (score 0); measurements are interpolated linearly between
them, a missed minimum throughput scores 0, and the overall score is the
lowest of the parts.

Latency requirements are judged on latency under load (the worse direction's
median) when a provider measured it, otherwise on idle latency. Packet loss is
used when a provider measures it.

The default profiles are starting points, not standards. Edit them in
``scores.toml`` in the data folder (``speedcheck scores --edit`` prints the
path and writes the defaults there if the file does not exist).
"""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .models import SpeedResult


@dataclass(frozen=True, slots=True)
class Profile:
    name: str
    min_download_mbps: float
    min_upload_mbps: float
    latency_ok_ms: float  # optimal: score 100 at or below
    latency_bad_ms: float  # unacceptable: score 0 at or above
    loss_ok_pct: float = 0.0
    loss_bad_pct: float = 5.0


# Starting points. Throughput minimums follow common vendor guidance for HD
# video calls (about 4 Mbps each way for group calls), 4K streaming (25 Mbps)
# and online games (modest bandwidth, strict latency). The latency endpoints
# follow the RPM classes: 10 ms excellent, 60 ms fair, 200 ms poor.
DEFAULT_PROFILES: tuple[Profile, ...] = (
    Profile("video_calls", 4.0, 4.0, latency_ok_ms=60, latency_bad_ms=300, loss_bad_pct=3.0),
    Profile("gaming", 5.0, 1.0, latency_ok_ms=30, latency_bad_ms=150, loss_bad_pct=2.0),
    Profile("streaming_4k", 25.0, 0.5, latency_ok_ms=200, latency_bad_ms=1000, loss_bad_pct=5.0),
)


def interpolate(value: float, ok: float, bad: float) -> float:
    """QoO linear score: 100 at ``ok`` or better, 0 at ``bad`` or worse."""
    if bad == ok:
        return 100.0 if value <= ok else 0.0
    fraction = (value - ok) / (bad - ok)
    return round(100.0 * min(1.0, max(0.0, 1.0 - fraction)), 1)


@dataclass(frozen=True, slots=True)
class Score:
    profile: str
    score: float | None  # None when there is nothing to judge
    limiting: str | None  # the part that set the score
    parts: dict[str, float] = field(default_factory=dict)

    @property
    def label(self) -> str:
        if self.score is None:
            return "unknown"
        if self.score >= 90:
            return "great"
        if self.score >= 70:
            return "good"
        if self.score >= 50:
            return "okay"
        if self.score > 0:
            return "poor"
        return "unusable"


def _pick_latency(results: Sequence[SpeedResult]) -> tuple[float | None, str | None]:
    # Worse direction's loaded median per result, then the median across results.
    # Not the 95th percentile: with about 20 probes per direction it is close to
    # the single worst sample, too noisy to call a line unusable.
    loaded = []
    for r in results:
        both = [v for v in (r.latency_loaded_down_ms, r.latency_loaded_up_ms) if v is not None]
        if both:
            loaded.append(max(both))
    if loaded:
        return _median(loaded), "loaded latency"
    idle = [r.latency_idle_ms for r in results if r.latency_idle_ms is not None]
    if idle:
        return _median(idle), "idle latency"
    return None, None


def _median(values: list[float]) -> float | None:
    return sorted(values)[len(values) // 2] if values else None


def score(results: Sequence[SpeedResult], profile: Profile) -> Score:
    ok = [r for r in results if r.status != "error"]
    down = _median([r.download_mbps for r in ok if r.download_mbps is not None])
    up = _median([r.upload_mbps for r in ok if r.upload_mbps is not None])
    latency, latency_source = _pick_latency(ok)
    loss = _median([r.packet_loss_pct for r in ok if r.packet_loss_pct is not None])

    parts: dict[str, float] = {}
    if down is not None:
        parts["download"] = 100.0 if down >= profile.min_download_mbps else 0.0
    if up is not None:
        parts["upload"] = 100.0 if up >= profile.min_upload_mbps else 0.0
    if latency is not None:
        parts[f"latency ({latency_source})"] = interpolate(
            latency, profile.latency_ok_ms, profile.latency_bad_ms
        )
    if loss is not None:
        parts["packet loss"] = interpolate(loss, profile.loss_ok_pct, profile.loss_bad_pct)
    if not parts:
        return Score(profile.name, None, None)
    limiting = min(parts, key=lambda k: parts[k])
    return Score(profile.name, parts[limiting], limiting, parts)


def config_path() -> Path:
    from .history import data_dir

    return data_dir() / "scores.toml"


def default_toml() -> str:
    lines = [
        "# speedcheck 'good for' profiles. Scores use the IETF Quality of Outcome method:",
        "# 100 at latency_ok_ms or better, 0 at latency_bad_ms or worse, linear between;",
        "# a missed minimum throughput scores 0; the lowest part is the score.",
        "",
    ]
    for p in DEFAULT_PROFILES:
        lines += [
            f"[{p.name}]",
            f"min_download_mbps = {p.min_download_mbps}",
            f"min_upload_mbps = {p.min_upload_mbps}",
            f"latency_ok_ms = {p.latency_ok_ms}",
            f"latency_bad_ms = {p.latency_bad_ms}",
            f"loss_ok_pct = {p.loss_ok_pct}",
            f"loss_bad_pct = {p.loss_bad_pct}",
            "",
        ]
    return "\n".join(lines)


def load_profiles(path: Path | None = None) -> tuple[Profile, ...]:
    path = path or config_path()
    if not path.exists():
        return DEFAULT_PROFILES
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    profiles = []
    for name, values in data.items():
        if isinstance(values, dict):
            profiles.append(Profile(name=name, **values))
    return tuple(profiles) or DEFAULT_PROFILES
