"""Ookla Speedtest through Ookla's official CLI (https://www.speedtest.net/apps/cli).

Speedcheck never accepts Ookla's licence on the user's behalf: if the binary
asks for acceptance, the provider stops with ``ProviderSetupRequired`` and says
which command to run once. The binary is located on PATH (``speedtest``) or
through ``SPEEDCHECK_OOKLA_BIN``, and must identify itself as "Speedtest by
Ookla" (the Python ``speedtest-cli`` installs a command with the same name).

JSON fields used: ``ping.latency/jitter``, ``download|upload.bandwidth``
(bytes per second), ``.bytes``, ``.elapsed`` (ms), ``.latency.iqm`` (loaded
latency), ``packetLoss`` (percent, absent when not measurable), ``isp``,
``interface.externalIp``, ``server.*`` and ``result.url``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from typing import Any

from ..errors import (
    MeasurementInvalid,
    ProviderSetupRequired,
    ProviderTimeout,
    ProviderUnavailable,
)
from ..models import ClientInfo, Method, ServerInfo, SpeedResult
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

INSTALL_HINT = (
    "install Ookla's official CLI (Windows: `winget install Ookla.Speedtest.CLI`; "
    "macOS: `brew install teamookla/speedtest/speedtest`; Linux: see "
    "https://www.speedtest.net/apps/cli), then run `speedtest` once to accept Ookla's licence"
)
LICENCE_HINT = (
    "Ookla's licence has not been accepted on this machine. Run `speedtest` once in a "
    "terminal and type YES to accept it (speedcheck will not accept it for you)."
)


def is_ookla(version_output: str) -> bool:
    return "speedtest by ookla" in version_output.lower()


def find_binary() -> str | None:
    """Path to Ookla's CLI, or None. Ignores the Python speedtest-cli script."""
    candidates = [os.environ.get("SPEEDCHECK_OOKLA_BIN"), shutil.which("speedtest")]
    local = os.environ.get("LOCALAPPDATA")
    if local:  # winget puts a link here even when PATH is not refreshed yet
        candidates.append(os.path.join(local, "Microsoft", "WinGet", "Links", "speedtest.exe"))
    for path in candidates:
        if not path or not os.path.exists(path):
            continue
        try:
            out = subprocess.run(
                [path, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if is_ookla(out.stdout + out.stderr):
            return path
    return None


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_result(payload: dict[str, Any]) -> dict[str, Any]:
    """Map Ookla's JSON result onto SpeedResult fields."""
    if payload.get("type") != "result":
        raise MeasurementInvalid(f"unexpected Ookla output type {payload.get('type')!r}")
    ping = payload.get("ping") or {}
    down = payload.get("download") or {}
    up = payload.get("upload") or {}
    server = payload.get("server") or {}
    iface = payload.get("interface") or {}

    def bandwidth(section: dict[str, Any]) -> float | None:
        bps = _num(section.get("bandwidth"))  # bytes per second
        return None if bps is None else round(bps * 8 / 1e6, 2)

    def loaded(section: dict[str, Any]) -> float | None:
        value = _num((section.get("latency") or {}).get("iqm"))
        return None if value is None else round(value, 2)

    loads = [v for v in (loaded(down), loaded(up)) if v is not None]
    ip = iface.get("externalIp")
    return {
        "download_mbps": bandwidth(down),
        "upload_mbps": bandwidth(up),
        "latency_idle_ms": _num(ping.get("latency")),
        "jitter_ms": _num(ping.get("jitter")),
        "latency_loaded_down_ms": loaded(down),
        "latency_loaded_up_ms": loaded(up),
        "latency_loaded_p95_ms": None,
        "packet_loss_pct": _num(payload.get("packetLoss")),
        "bytes_received": int(down.get("bytes") or 0),
        "bytes_sent": int(up.get("bytes") or 0),
        "server": ServerInfo(
            name=server.get("name"),
            host=server.get("host"),
            city=server.get("location"),
            country=server.get("country"),
        ),
        "client": ClientInfo(
            ip=ip,
            isp=payload.get("isp"),
            ip_version=None if not ip else (6 if ":" in ip else 4),
        ),
        "raw": {
            "result_url": (payload.get("result") or {}).get("url"),
            "server_id": server.get("id"),
            "is_vpn": iface.get("isVpn"),
            "loaded_latency_worst_ms": max(loads) if loads else None,
        },
    }


class OoklaProvider(Provider):
    name = "ookla"
    title = "Ookla Speedtest via Ookla's official CLI"
    method = Method(
        name="ookla-cli/1",
        transport="binary",
        aggregation="Ookla's own result (multi-stream); loaded latency = IQM",
        streams_down=None,
        streams_up=None,
    )
    capabilities = frozenset(
        {
            Capability.DOWNLOAD,
            Capability.UPLOAD,
            Capability.IDLE_LATENCY,
            Capability.JITTER,
            Capability.LOADED_LATENCY,
            Capability.LOSS,
        }
    )
    requires = frozenset({Requirement.OOKLA_BINARY})

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary

    @property
    def binary(self) -> str | None:
        if self._binary is None:
            self._binary = find_binary() or ""
        return self._binary or None

    def available(self) -> Availability:
        if self.binary is None:
            return Availability(False, "setup_required", INSTALL_HINT)
        return Availability.yes()

    def command(self, opts: RunOptions) -> list[str]:
        assert self.binary is not None
        cmd = [self.binary, "--format=json", "--progress=no"]
        if opts.server:
            cmd += ["--server-id", opts.server]
        return cmd

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        if self.binary is None:
            raise ProviderSetupRequired(INSTALL_HINT)
        if not (opts.download and opts.upload):
            raise ProviderUnavailable("Ookla's CLI cannot skip download or upload")
        clock = Stopwatch()
        progress(ProgressEvent(self.name, "running", message="Ookla CLI"))
        proc = await asyncio.create_subprocess_exec(
            *self.command(opts),
            stdin=asyncio.subprocess.DEVNULL,  # never answer the licence prompt
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await proc.communicate()
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        stdout = stdout_b.decode("utf-8", "replace")
        stderr = stderr_b.decode("utf-8", "replace")
        combined = (stdout + stderr).lower()
        if (
            "license" in combined
            and ("accept" in combined or "yes" in combined)
            and (proc.returncode != 0 or '"type":"result"' not in stdout.replace(" ", ""))
        ):
            raise ProviderSetupRequired(LICENCE_HINT)

        payload = None
        for line in stdout.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    candidate = json.loads(line)
                except ValueError:
                    continue
                if candidate.get("type") == "result":
                    payload = candidate
                elif candidate.get("type") == "log" and candidate.get("level") == "error":
                    message = candidate.get("message", "")
                    if "timeout" in message.lower():
                        raise ProviderTimeout(f"Ookla: {message}")
                    raise ProviderUnavailable(f"Ookla: {message}")
        if payload is None:
            detail = (stderr or stdout).strip().splitlines()
            raise ProviderUnavailable(
                f"Ookla CLI exited {proc.returncode} without a result"
                + (f": {detail[-1]}" if detail else "")
            )
        fields = parse_result(payload)
        progress(ProgressEvent(self.name, "done"))
        return SpeedResult(
            provider=self.name,
            method=self.method,
            duration_s=round(clock.elapsed, 3),
            **fields,
        )
