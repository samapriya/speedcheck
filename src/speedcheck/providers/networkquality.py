"""Apple's built-in ``networkQuality`` tool (macOS 12 Monterey and later).

Runs ``networkQuality -c`` (machine-readable output) and maps it onto a
SpeedResult. Used to cross-check the native ``rpm`` provider.

Unverified: this was written on Windows, so the parsing accepts the key
names known from several macOS versions (``dl_throughput``/``ul_throughput``
in bits per second, ``responsiveness`` or ``dl_responsiveness``/
``ul_responsiveness`` in RPM, ``base_rtt`` in ms) and ignores anything else.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from typing import Any

from ..errors import ProviderSetupRequired, ProviderUnavailable
from ..models import ClientInfo, Method, SpeedResult
from ..timing import Stopwatch
from .base import (
    Availability,
    Capability,
    ProgressCallback,
    ProgressEvent,
    Provider,
    Requirement,
    RunOptions,
    no_progress,
)
from .responsiveness import classify


def _num(data: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


def parse_output(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ProviderUnavailable("networkQuality did not print JSON") from exc
    if not isinstance(data, dict):
        raise ProviderUnavailable("networkQuality printed unexpected JSON")
    rpm = _num(data, "responsiveness")
    if rpm is None:
        parts = [v for v in (_num(data, "dl_responsiveness"), _num(data, "ul_responsiveness")) if v]
        rpm = min(parts) if parts else None
    down = _num(data, "dl_throughput")
    up = _num(data, "ul_throughput")
    return {
        "rpm": None if rpm is None else round(rpm),
        "responsiveness_class": None if rpm is None else classify(rpm),
        "download_mbps": None if down is None else round(down / 1e6, 2),
        "upload_mbps": None if up is None else round(up / 1e6, 2),
        "latency_idle_ms": _num(data, "base_rtt"),
        "client": ClientInfo(interface_type=data.get("interface_name")),
        "raw": data,
    }


class NetworkQualityProvider(Provider):
    name = "networkquality"
    title = "Apple networkQuality (macOS built-in)"
    method = Method(
        name="apple-networkquality/1",
        transport="binary",
        aggregation="Apple's networkQuality result; RPM per Apple",
    )
    capabilities = frozenset(
        {Capability.DOWNLOAD, Capability.UPLOAD, Capability.IDLE_LATENCY, Capability.RPM}
    )
    requires = frozenset({Requirement.MACOS})

    def __init__(self, binary: str | None = None, *, platform: str | None = None) -> None:
        self.platform = platform or sys.platform
        self.binary = binary or shutil.which("networkQuality")

    def available(self) -> Availability:
        if self.platform != "darwin":
            return Availability(False, "setup_required", "macOS only (built into macOS 12+)")
        if not self.binary:
            return Availability(False, "setup_required", "networkQuality not found (macOS 12+)")
        return Availability.yes()

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        if not self.available().ok or not self.binary:
            raise ProviderSetupRequired(self.available().reason or "networkQuality unavailable")
        clock = Stopwatch()
        progress(ProgressEvent(self.name, "running", message="networkQuality"))
        proc = await asyncio.create_subprocess_exec(
            self.binary,
            "-c",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await proc.communicate()
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        if proc.returncode != 0:
            detail = stderr.decode("utf-8", "replace").strip().splitlines()
            raise ProviderUnavailable(
                f"networkQuality exited {proc.returncode}" + (f": {detail[-1]}" if detail else "")
            )
        fields = parse_output(stdout.decode("utf-8", "replace"))
        progress(ProgressEvent(self.name, "done"))
        return SpeedResult(
            provider=self.name, method=self.method, duration_s=round(clock.elapsed, 3), **fields
        )
