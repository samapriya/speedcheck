"""Cloudflare speed test (speed.cloudflare.com), following Cloudflare's published method.

Source: the @cloudflare/speedtest engine README (default measurement sequence,
bandwidthPercentile 0.9, bandwidthMinRequestDuration 10 ms,
bandwidthFinishRequestDuration 1000 ms, latencyPercentile 0.5).

Server time comes from the ``Server-Timing`` header, which now carries several
entries (``cfSpeedEdge;dur=4, cfSpeedWorker;dur=1955, cfL4;desc=...``); the
server's time is the sum of every ``dur=``. For uploads, cfSpeedWorker is the
time the server spent receiving the body, so upload speed is bits divided by
server time.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import ssl
from dataclasses import dataclass, field
from typing import Literal

import httpx

from .. import __version__
from ..errors import (
    NoConnectivity,
    ProviderBlocked,
    ProviderTimeout,
    ProviderUnavailable,
    SpeedcheckError,
)
from ..models import ClientInfo, Method, ServerInfo, SpeedResult
from ..timing import DataBudget, Stopwatch, jitter, loaded_latency, median, percentile
from .base import Capability, ProgressCallback, ProgressEvent, Provider, RunOptions, no_progress

Kind = Literal["latency", "download", "upload"]


@dataclass(frozen=True, slots=True)
class Step:
    kind: Kind
    bytes: int
    count: int
    bypass_min_duration: bool = False


# The engine's default sequence, in order.
DEFAULT_SEQUENCE: tuple[Step, ...] = (
    Step("latency", 0, 1),
    Step("download", 100_000, 1, bypass_min_duration=True),
    Step("latency", 0, 20),
    Step("download", 100_000, 9),
    Step("download", 1_000_000, 8),
    Step("upload", 100_000, 8),
    Step("upload", 1_000_000, 6),
    Step("download", 10_000_000, 6),
    Step("upload", 10_000_000, 4),
    Step("download", 25_000_000, 4),
    Step("upload", 25_000_000, 4),
    Step("download", 100_000_000, 3),
    Step("upload", 50_000_000, 3),
    Step("download", 250_000_000, 2),
)

BANDWIDTH_PERCENTILE = 0.9
MIN_REQUEST_S = 0.010
FINISH_REQUEST_S = 1.0
# Loaded latency (engine: loadedLatencyThrottle 400 ms, loadedRequestMinDuration
# 250 ms, loadedLatencyMaxPoints 20).
LOADED_PROBE_INTERVAL_S = 0.4
LOADED_MIN_REQUEST_S = 0.25
LOADED_MAX_POINTS = 20
# Stop starting new steps after this share of --timeout and report what we have.
SOFT_DEADLINE_SHARE = 0.75

_DUR_RE = re.compile(r"(?:^|[\s,;])dur=([0-9.]+)")


def parse_server_time(header: str | None) -> float:
    """Server processing time in seconds: the sum of every ``dur=`` entry."""
    if not header:
        return 0.0
    return sum(float(m.group(1)) for m in _DUR_RE.finditer(header)) / 1e3


def parse_trace(text: str) -> dict[str, str]:
    """Parse the ``key=value`` lines returned by ``/cdn-cgi/trace``."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key.strip()] = value.strip()
    return out


@dataclass
class _Sample:
    kind: Kind
    size: int
    duration_s: float  # client side, request start to body end
    ttfb_s: float  # client side, request start to response headers
    server_s: float

    @property
    def transfer_s(self) -> float:
        if self.kind == "upload" and self.server_s > 0:
            return self.server_s
        return max(self.duration_s - self.server_s, 1e-9)

    @property
    def mbps(self) -> float:
        return self.size * 8 / self.transfer_s / 1e6

    @property
    def latency_ms(self) -> float:
        return max(self.ttfb_s - self.server_s, 0.0) * 1e3


@dataclass
class _State:
    samples: list[_Sample] = field(default_factory=list)
    finished: set[str] = field(default_factory=set)
    capped: dict[str, int] = field(default_factory=dict)  # direction -> refused size
    stalled: dict[str, int] = field(default_factory=dict)  # direction -> size that timed out
    budget: DataBudget = field(default_factory=lambda: DataBudget(None))
    hit_data_cap: bool = False
    out_of_time: bool = False
    bytes_sent: int = 0
    bytes_received: int = 0
    probe_client: httpx.AsyncClient | None = None
    loaded: dict[str, list[float]] = field(default_factory=lambda: {"download": [], "upload": []})


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code in (403, 429):
        raise ProviderBlocked(f"Cloudflare answered HTTP {response.status_code}")
    if response.status_code >= 400:
        raise ProviderUnavailable(f"Cloudflare answered HTTP {response.status_code}")


class CloudflareProvider(Provider):
    name = "cloudflare"
    title = "Cloudflare speed test (speed.cloudflare.com)"
    method = Method(
        name="cloudflare-blocks/1",
        transport="https",
        aggregation="p90 of requests >= 10 ms; latency = median TTFB minus server time",
        streams_down=1,
        streams_up=1,
    )
    capabilities = frozenset(
        {
            Capability.DOWNLOAD,
            Capability.UPLOAD,
            Capability.IDLE_LATENCY,
            Capability.JITTER,
            Capability.LOADED_LATENCY,
        }
    )

    def __init__(
        self,
        base_url: str = "https://speed.cloudflare.com",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sequence: tuple[Step, ...] = DEFAULT_SEQUENCE,
    ) -> None:
        self.base_url = base_url
        self.transport = transport
        self.sequence = sequence

    def _client(self, opts: RunOptions) -> httpx.AsyncClient:
        transport = self.transport
        if transport is None and opts.ip_version is not None:
            local = "0.0.0.0" if opts.ip_version == 4 else "::"
            transport = httpx.AsyncHTTPTransport(local_address=local)
        return httpx.AsyncClient(
            base_url=self.base_url,
            transport=transport,
            timeout=httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0),
            headers={"User-Agent": f"speedcheck/{__version__}"},
        )

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        clock = Stopwatch()
        state = _State(budget=DataBudget(opts.max_data_mb))
        try:
            async with self._client(opts) as client, self._client(opts) as probe_client:
                # Loaded-latency probes use their own connection, so they queue
                # behind the transfer in the network, not inside one TCP stream.
                state.probe_client = probe_client
                progress(ProgressEvent(self.name, "setup", message="locating"))
                trace = await self._trace(client)
                for step in self.sequence:
                    if clock.elapsed > opts.timeout_s * SOFT_DEADLINE_SHARE:
                        # Report what we have instead of hitting the hard deadline.
                        state.out_of_time = True
                        break
                    if step.kind == "download" and not opts.download:
                        continue
                    if step.kind == "upload" and not opts.upload:
                        continue
                    if step.kind in state.finished and not step.bypass_min_duration:
                        continue
                    await self._run_step(client, step, state, progress)
        except SpeedcheckError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"Cloudflare request timed out: {exc!r}") from exc
        except httpx.ConnectError as exc:
            raise NoConnectivity(f"could not connect to Cloudflare: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"Cloudflare request failed: {exc!r}") from exc
        except ssl.SSLError as exc:
            raise ProviderUnavailable(f"TLS error talking to Cloudflare: {exc}") from exc

        progress(ProgressEvent(self.name, "done"))
        return self._result(trace, state, clock.elapsed)

    async def _trace(self, client: httpx.AsyncClient) -> dict[str, str]:
        response = await client.get("/cdn-cgi/trace")
        _raise_for_status(response)
        return parse_trace(response.text)

    async def _run_step(
        self,
        client: httpx.AsyncClient,
        step: Step,
        state: _State,
        progress: ProgressCallback,
    ) -> None:
        body = b"0" * step.bytes if step.kind == "upload" else None
        set_durations: list[float] = []
        for i in range(step.count):
            if not state.budget.allows(step.bytes):
                if step.kind != "latency":
                    state.finished.add(step.kind)
                    state.hit_data_cap = True
                return
            state.budget.add(step.bytes)
            try:
                if step.kind == "latency" or state.probe_client is None:
                    sample = await self._request(client, step, body)
                else:
                    sample = await self._request_with_probes(client, step, body, state)
            except httpx.TimeoutException:
                # One stalled transfer on a busy line should not throw away the
                # samples already collected in this direction.
                if step.kind != "latency" and any(s.kind == step.kind for s in state.samples):
                    state.finished.add(step.kind)
                    state.stalled[step.kind] = step.bytes
                    return
                raise
            except ProviderBlocked:
                # Cloudflare refuses some sizes from the engine's sequence
                # (it can answer 403 to downloads above 50 MB). If smaller
                # sizes in this direction worked, end the ramp here instead of
                # failing the whole test.
                if step.kind != "latency" and any(s.kind == step.kind for s in state.samples):
                    state.finished.add(step.kind)
                    state.capped[step.kind] = step.bytes
                    return
                raise
            state.samples.append(sample)
            if step.kind == "upload":
                state.bytes_sent += step.bytes
            else:
                state.bytes_received += step.bytes
            set_durations.append(sample.duration_s)
            progress(
                ProgressEvent(
                    self.name,
                    step.kind,
                    mbps=None if step.kind == "latency" else sample.mbps,
                    fraction=(i + 1) / step.count,
                )
            )
        # The finish rule applies to real sets, not the single-request estimate
        # step: one stalled estimate request, such as a Wi-Fi hiccup, would
        # otherwise end the whole download test.
        if (
            step.kind != "latency"
            and not step.bypass_min_duration
            and (median(set_durations) or 0.0) >= FINISH_REQUEST_S
        ):
            state.finished.add(step.kind)

    async def _probe(self, client: httpx.AsyncClient) -> float:
        """One zero-byte request: TTFB minus server time, in ms."""
        clock = Stopwatch()
        response = await client.send(
            client.build_request("GET", "/__down", params={"bytes": 0}), stream=True
        )
        try:
            ttfb = clock.elapsed
            await response.aread()
        finally:
            await response.aclose()
        server_s = parse_server_time(response.headers.get("server-timing"))
        return max(ttfb - server_s, 0.0) * 1e3

    async def _request_with_probes(
        self, client: httpx.AsyncClient, step: Step, body: bytes | None, state: _State
    ) -> _Sample:
        """Run a transfer while probing latency on the second connection."""
        assert state.probe_client is not None
        probes: list[float] = []
        stop = asyncio.Event()

        async def prober() -> None:
            while not stop.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), LOADED_PROBE_INTERVAL_S)
                    return
                with contextlib.suppress(httpx.HTTPError):
                    probes.append(await self._probe(state.probe_client))  # type: ignore[arg-type]

        task = asyncio.create_task(prober())
        try:
            sample = await self._request(client, step, body)
        finally:
            stop.set()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, timeout=5)
            task.cancel()
        # Only transfers long enough to load the line count (engine: 250 ms).
        if sample.duration_s >= LOADED_MIN_REQUEST_S:
            kept = state.loaded[step.kind] + probes
            state.loaded[step.kind] = kept[-LOADED_MAX_POINTS:]
        return sample

    async def _request(self, client: httpx.AsyncClient, step: Step, body: bytes | None) -> _Sample:
        if step.kind == "upload":
            request = client.build_request("POST", "/__up", content=body)
        else:
            request = client.build_request("GET", "/__down", params={"bytes": step.bytes})
        clock = Stopwatch()
        response = await client.send(request, stream=True)
        try:
            ttfb = clock.elapsed
            _raise_for_status(response)
            await response.aread()
            duration = clock.elapsed
        finally:
            await response.aclose()
        return _Sample(
            kind=step.kind,
            size=step.bytes,
            duration_s=duration,
            ttfb_s=ttfb,
            server_s=parse_server_time(response.headers.get("server-timing")),
        )

    def _result(self, trace: dict[str, str], state: _State, elapsed: float) -> SpeedResult:
        def bandwidth(kind: Kind) -> float | None:
            samples = [s for s in state.samples if s.kind == kind]
            usable = [s.mbps for s in samples if s.duration_s >= MIN_REQUEST_S]
            # A very fast or local link can finish every request in under 10 ms;
            # use everything rather than report nothing.
            values = usable or [s.mbps for s in samples]
            p = percentile(values, BANDWIDTH_PERCENTILE)
            return None if p is None else round(p, 2)

        latencies = [s.latency_ms for s in state.samples if s.kind == "latency"]
        lat = median(latencies)
        jit = jitter(latencies)
        ip = trace.get("ip")
        loaded = loaded_latency(lat, state.loaded["download"], state.loaded["upload"])
        return SpeedResult(
            provider=self.name,
            method=self.method,
            download_mbps=bandwidth("download"),
            upload_mbps=bandwidth("upload"),
            latency_idle_ms=None if lat is None else round(lat, 2),
            jitter_ms=None if jit is None else round(jit, 2),
            latency_loaded_down_ms=loaded["latency_loaded_down_ms"],
            latency_loaded_up_ms=loaded["latency_loaded_up_ms"],
            latency_loaded_p95_ms=loaded["latency_loaded_p95_ms"],
            bytes_sent=state.bytes_sent,
            bytes_received=state.bytes_received,
            duration_s=round(elapsed, 3),
            server=ServerInfo(
                name="Cloudflare", host="speed.cloudflare.com", colo=trace.get("colo")
            ),
            client=ClientInfo(
                ip=ip,
                ip_version=None if not ip else (6 if ":" in ip else 4),
            ),
            raw={
                "country": trace.get("loc"),
                "size_refused": state.capped or None,
                "size_timed_out": state.stalled or None,
                "stopped_early_for_time": state.out_of_time,
                "loaded_latency_increase_ms": {
                    "median_minus_idle": loaded["increase_median_ms"],
                    "p95_minus_idle": loaded["increase_p95_ms"],
                },
                "loaded_samples": {k: len(v) for k, v in state.loaded.items()},
                "data_cap_reached": state.hit_data_cap,
                "samples": [
                    {
                        "kind": s.kind,
                        "bytes": s.size,
                        "duration_ms": round(s.duration_s * 1e3, 2),
                        "server_ms": round(s.server_s * 1e3, 2),
                    }
                    for s in state.samples
                ],
            },
        )
