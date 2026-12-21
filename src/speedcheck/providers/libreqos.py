"""LibreQoS bufferbloat test through LibreQoE's command-line client.

The client (``libreqos-test``, https://test.libreqos.com/cli/) runs the
"Standard" test of bufferbloat.libreqos.com: an idle baseline, then download,
upload and both directions at once, timing latency probes throughout. It is
the only test here that loads both directions together, which is what a
video call on a busy line sees.

* The client is Linux-only (x86_64 and aarch64, statically linked). On
  Windows it runs inside WSL; the provider finds it there.
* ``--no-submit`` is always passed. Without it the client uploads the result
  to LibreQoS's public rankings.
* A run takes 60 to 100 s and moves as much data as the line carries (about
  1.9 GB at 500 Mbps). It cannot be shortened, capped, limited to one
  direction or to IPv4/IPv6. So ``run --all`` leaves it out; run it by name.

Results come from two outputs of the client (version 0.1.20, behaviour
version 4): the ``--json`` summary (throughput, LibreQoS's grades and
"bloat" = 90th percentile loaded minus 5th percentile idle latency, QoO
scores, loss) and the ``--export-samples`` file, whose per-probe latencies
give medians, jitter and the 95th percentile computed the same way as the
other providers. The session id in the export is not kept.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, ClassVar

from ..errors import MeasurementInvalid, ProviderSetupRequired, ProviderUnavailable
from ..models import Method, ServerInfo, SpeedResult
from ..timing import Stopwatch, jitter, loaded_latency, median, percentile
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

BINARY = "libreqos-test"
MIN_TIMEOUT_S = 180.0
INSTALL_HINT = (
    "install LibreQoS's test client: on Linux run "
    "`curl -fsSL https://download.libreqos.com/cli/install.sh | sh`; on Windows run the "
    "same command inside WSL (`wsl`). Or set SPEEDCHECK_LIBREQOS_BIN to the binary's path "
    "(inside WSL on Windows)"
)
# Finds the binary; ~/.local/bin is where the installer puts it and is often
# missing from a non-login PATH.
_FIND = (
    f'command -v {BINARY} 2>/dev/null || {{ test -x "$HOME/.local/bin/{BINARY}" '
    f'&& echo "$HOME/.local/bin/{BINARY}"; }}'
)
# Runs the test, prints the JSON summary, then the samples export. $0 is the binary.
_RUN = (
    'f=$(mktemp) || exit 1; "$0" --json --no-submit --no-tui --export-samples "$f"; '
    'rc=$?; printf "\\n"; cat "$f" 2>/dev/null; rm -f "$f"; exit $rc'
)


def _wsl() -> str | None:
    return shutil.which("wsl.exe") or shutil.which("wsl")


def find_command() -> list[str] | None:
    """``prefix + [binary]`` where prefix runs a shell command in the right place
    (nothing on Linux, ``wsl.exe -e`` on Windows), or None if not installed."""
    override = os.environ.get("SPEEDCHECK_LIBREQOS_BIN")
    if sys.platform != "win32":
        if override:
            return [override] if os.path.exists(override) else None
        local = Path.home() / ".local" / "bin" / BINARY
        found = shutil.which(BINARY) or (str(local) if local.exists() else None)
        return [found] if found else None
    wsl = _wsl()
    if not wsl:
        return None
    probe = f'test -x "{override}" && echo "{override}"' if override else _FIND
    try:
        out = subprocess.run(
            [wsl, "-e", "sh", "-c", probe],
            capture_output=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    # wsl.exe prints its own errors in UTF-16; a real path is plain ASCII.
    lines = out.stdout.decode("utf-8", "replace").strip().splitlines()
    if out.returncode != 0 or not lines or not lines[-1].startswith("/"):
        return None
    return [wsl, "-e", lines[-1]]


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _r(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def split_documents(text: str) -> list[dict[str, Any]]:
    """Every top-level JSON object in ``text`` (summary, then the export)."""
    decoder = json.JSONDecoder()
    docs: list[dict[str, Any]] = []
    i = 0
    while True:
        i = text.find("{", i)
        if i < 0:
            return docs
        try:
            doc, end = decoder.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(doc, dict):
            docs.append(doc)
        i = end


def _latencies(samples: dict[str, Any] | None) -> dict[str, list[float]]:
    """Counted, answered probe RTTs per phase, in time order."""
    out: dict[str, list[float]] = {}
    if not samples:
        return out
    rows = sorted(samples.get("latencySamples") or [], key=lambda s: s.get("elapsedMs") or 0)
    for s in rows:
        rtt = _num(s.get("rttMs"))
        if s.get("counted") and not s.get("loss") and rtt is not None:
            out.setdefault(str(s.get("phase")), []).append(rtt)
    return out


def _bytes(samples: dict[str, Any] | None, direction: str) -> int:
    if not samples:
        return 0
    return sum(
        int(t.get("bytes") or 0)
        for t in samples.get("transferSamples") or []
        if t.get("direction") == direction
    )


def parse_result(summary: dict[str, Any], samples: dict[str, Any] | None = None) -> dict[str, Any]:
    """Map the client's summary (and, if present, its samples export) onto
    SpeedResult fields."""
    down = _num(summary.get("downloadThroughputMbps"))
    up = _num(summary.get("uploadThroughputMbps"))
    if down is None and up is None:
        raise MeasurementInvalid("the LibreQoS result has no throughput figures")
    qoo = summary.get("qoo") or {}
    by_phase = (qoo.get("inputs") or {}).get("latencyByPhase") or {}

    def summary_p95(phase: str) -> float | None:
        return _num((by_phase.get(phase) or {}).get("p95"))

    lat = _latencies(samples)
    baseline = lat.get("baseline", [])
    idle = median(baseline) if baseline else _num(summary.get("baselineRtt"))
    if lat.get("download") or lat.get("upload"):
        loaded = loaded_latency(idle, lat.get("download", []), lat.get("upload", []))
    else:  # no samples: LibreQoS's own 95th percentiles only
        p95s = [v for v in (summary_p95("download"), summary_p95("upload")) if v is not None]
        worst = max(p95s) if p95s else None
        loaded = {
            "latency_loaded_down_ms": None,
            "latency_loaded_up_ms": None,
            "latency_loaded_p95_ms": _r(worst),
            "increase_median_ms": None,
            "increase_p95_ms": _r(None if idle is None or worst is None else worst - idle),
        }
    both = lat.get("bidirectional", [])
    jit = jitter(baseline)
    insights = summary.get("standardInsights") or {}
    return {
        "download_mbps": _r(down),
        "upload_mbps": _r(up),
        "latency_idle_ms": _r(idle),
        "jitter_ms": _r(jit),
        "latency_loaded_down_ms": loaded["latency_loaded_down_ms"],
        "latency_loaded_up_ms": loaded["latency_loaded_up_ms"],
        "latency_loaded_p95_ms": loaded["latency_loaded_p95_ms"],
        "packet_loss_pct": _num(insights.get("lossPct")),
        "bytes_received": _bytes(samples, "download"),
        "bytes_sent": _bytes(samples, "upload"),
        "raw": {
            "grade": summary.get("totalGrade"),
            "grades": {
                "download": summary.get("downloadGrade"),
                "upload": summary.get("uploadGrade"),
                "bidirectional": summary.get("bidirectionalGrade"),
            },
            # LibreQoS's own increase: p90 loaded minus p5 idle, per phase.
            "bloat_ms": {
                "download": _num(summary.get("downloadBloat")),
                "upload": _num(summary.get("uploadBloat")),
                "bidirectional": _num(summary.get("bidirectionalBloat")),
            },
            # Both directions loaded at once: unique to this test.
            "bidirectional": {
                "mbps": _num(summary.get("bidirectionalThroughputMbps")),
                "latency_median_ms": _r(median(both)) if both else None,
                "latency_p95_ms": _r(percentile(both, 0.95)) if both else None,
            },
            "baseline_rtt_ms": _num(summary.get("baselineRtt")),
            "loaded_latency_increase_ms": {
                "median_minus_idle": loaded["increase_median_ms"],
                "p95_minus_idle": loaded["increase_p95_ms"],
            },
            "qoo_scores": {k: _r(_num(v)) for k, v in (qoo.get("scores") or {}).items()},
            "probes": insights.get("totalProbes"),
            "samples": samples is not None,
            "client_duration_ms": summary.get("durationMs"),
            "behavior_version": summary.get("behaviorVersion"),
        },
    }


class LibreQoSProvider(Provider):
    name = "libreqos"
    title = "LibreQoS bufferbloat test (LibreQoS CLI; Linux, or WSL on Windows); ~1.5 min"
    method = Method(
        name="libreqos-cli/1",
        transport="binary",
        aggregation=(
            "LibreQoS Standard test (idle, download, upload, both at once); "
            "loaded latency = median of LibreQoS's probes per phase"
        ),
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
    requires = frozenset({Requirement.LIBREQOS_BINARY})
    min_timeout_s: ClassVar[float | None] = MIN_TIMEOUT_S
    explicit_only: ClassVar[bool] = True  # not part of `run --all`

    _cached: ClassVar[list[str] | None] = None
    _looked: ClassVar[bool] = False

    def __init__(self, command: list[str] | None = None) -> None:
        self._command = command

    @property
    def command(self) -> list[str] | None:
        if self._command is None:
            cls = type(self)
            if not cls._looked:  # starting WSL costs a second or two: once per process
                cls._cached, cls._looked = find_command(), True
            self._command = cls._cached or []
        return self._command or None

    def available(self) -> Availability:
        if self.command is None:
            return Availability(False, "setup_required", INSTALL_HINT)
        return Availability.yes()

    def argv(self) -> list[str]:
        command = self.command
        assert command is not None
        *prefix, binary = command
        return [*prefix, "sh", "-c", _RUN, binary]

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        if self.command is None:
            raise ProviderSetupRequired(INSTALL_HINT)
        if not (opts.download and opts.upload):
            raise ProviderUnavailable("the LibreQoS test always measures both directions")
        if opts.max_data_mb is not None:
            raise ProviderUnavailable(
                "the LibreQoS test cannot cap the data it uses (--max-data); it runs at "
                "full speed for about a minute (about 1.9 GB at 500 Mbps)"
            )
        if opts.ip_version is not None:
            raise ProviderUnavailable("the LibreQoS test cannot be limited to IPv4 or IPv6")
        clock = Stopwatch()
        progress(ProgressEvent(self.name, "running", message="LibreQoS test, 1 to 2 minutes"))
        proc = await asyncio.create_subprocess_exec(
            *self.argv(),
            stdin=asyncio.subprocess.DEVNULL,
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
        docs = split_documents(stdout)
        summary = next((d for d in docs if "downloadThroughputMbps" in d), None)
        samples = next((d for d in docs if "latencySamples" in d), None)
        if summary is None and samples is not None:
            summary = samples.get("summary")
        if not summary:
            detail = [line.strip() for line in (stderr or stdout).splitlines() if line.strip()]
            raise ProviderUnavailable(
                f"LibreQoS test exited {proc.returncode} without a result"
                + (f": {detail[-1]}" if detail else "")
            )
        fields = parse_result(summary, samples)
        progress(ProgressEvent(self.name, "done"))
        return SpeedResult(
            provider=self.name,
            method=self.method,
            duration_s=round(clock.elapsed, 3),
            server=ServerInfo(name="LibreQoS"),
            **fields,
        )
