"""Responsiveness under working conditions (RPM), from draft-ietf-ippm-responsiveness-09.

How it works:

1. Fetch ``https://<server>/.well-known/nq`` (or a config URL given with
   ``--server``): ``{"version": 1, "urls": {"small_download_url",
   "large_download_url", "upload_url"}}``.
2. Load the line with HTTP/2 connections, downloading and uploading at the same
   time (as Apple's networkQuality does). One connection of each kind is added
   every interval until goodput saturates (std-dev of the last MAD moving
   averages below SDT of the current one) or MNP connections are open.
3. Throughout, send probe pairs: a *foreign* probe on a brand-new connection
   (timing TCP connect, TLS handshake per round trip, and a 1-byte GET), and a
   *self* probe, a 1-byte GET multiplexed on a random load connection.
4. ``RPM = (60000 / mean(TM(tcp_f), TM(tls_f), TM(http_f)) + 60000 / TM(http_l)) / 2``,
   TM = single-sided trimmed mean keeping the best 95%, over the last MAD
   intervals. Stop when responsiveness is stable, or at the deadline
   (reported as ``partial`` with the RPM so far).

Deviations from the draft defaults, recorded in ``raw.parameters``:

* interval 1 s instead of 5 s, so a test fits in about 20 s;
* at most 10 probe pairs per second instead of 100: Python's TLS handshakes
  would otherwise compete with the load for the CPU;
* ``test_endpoint`` in the config is ignored; the URL host is used.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import ssl
import statistics
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from .. import __version__
from ..errors import (
    NoConnectivity,
    ProviderBlocked,
    ProviderSetupRequired,
    ProviderUnavailable,
)
from ..models import Method, ResponsivenessClass, ServerInfo, SpeedResult
from ..timing import DataBudget, Stopwatch, mbps, trimmed_mean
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

MAD = 4
INTERVAL_S = 1.0
TRIM_KEEP = 0.95
SDT = 0.05
INP = 1
INC = 1
MNP = 16  # total load connections (download + upload)
PROBE_PAIRS_PER_S = 10
DEADLINE_S = 20.0
UPLOAD_BLOCK = 256 * 1024

SERVER_HINT = (
    "the RPM test needs a server: speedcheck run rpm --server HOST "
    "(a server that publishes /.well-known/nq) or --server https://HOST/path/to/config"
)


def classify(rpm: float) -> ResponsivenessClass:
    """Classes from the draft's anchor points: 300 (200 ms), 1000, 6000 (10 ms)."""
    if rpm <= 300:
        return "poor"
    if rpm <= 1000:
        return "fair"
    if rpm <= 6000:
        return "good"
    return "excellent"


def config_url(server: str) -> str:
    if "://" not in server:
        server = "https://" + server
    host_only = server.split("://", 1)[1].rstrip("/")
    if "/" not in host_only:
        return server.rstrip("/") + "/.well-known/nq"
    return server


def parse_config(text: str) -> dict[str, str]:
    """Return the three URLs. Tolerates the draft's own example, which lacks a comma."""
    try:
        data = json.loads(text)
    except ValueError:
        try:
            data = json.loads(text.replace("}\n", "},\n", 1))
        except ValueError as exc:
            raise ProviderUnavailable("the RPM server config is not valid JSON") from exc
    if str(data.get("version")) != "1":
        raise ProviderUnavailable(f"unsupported RPM config version {data.get('version')!r}")
    urls = data.get("urls") or {}
    keys = ("small_download_url", "large_download_url", "upload_url")
    if not all(isinstance(urls.get(k), str) for k in keys):
        raise ProviderUnavailable("the RPM server config is missing a required URL")
    return {k: urls[k] for k in keys}


def is_stable(values: list[float]) -> bool:
    """Draft rule: std-dev of the last MAD values below SDT of the current value."""
    if len(values) < MAD:
        return False
    window = values[-MAD:]
    current = window[-1]
    return current > 0 and statistics.pstdev(window) < SDT * current


def rpm_from(
    tcp: list[float], tls: list[float], http_f: list[float], http_l: list[float]
) -> dict[str, float | None]:
    """Foreign, loaded and overall responsiveness from probe timings in ms."""
    means = [trimmed_mean(x, TRIM_KEEP) for x in (tcp, tls, http_f) if x]
    parts = [p for p in means if p]
    foreign = 60000 / (sum(parts) / len(parts)) if parts else None
    tm_l = trimmed_mean(http_l, TRIM_KEEP) if http_l else None
    loaded = 60000 / tm_l if tm_l else None
    values = [v for v in (foreign, loaded) if v is not None]
    overall = sum(values) / len(values) if values else None
    return {"foreign": foreign, "loaded": loaded, "rpm": overall, "loaded_ms": tm_l}


@dataclass
class _Probe:
    interval: int
    tcp_ms: float | None = None
    tls_ms: float | None = None
    http_f_ms: float | None = None
    http_l_ms: float | None = None


@dataclass
class _Load:
    client: httpx.AsyncClient
    kind: str  # "download" or "upload"
    task: asyncio.Task[None] | None = None


@dataclass
class _State:
    urls: dict[str, str]
    bytes_down: int = 0
    bytes_up: int = 0
    interval: int = 0
    loads: list[_Load] = field(default_factory=list)
    probes: list[_Probe] = field(default_factory=list)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    errors: list[BaseException] = field(default_factory=list)


class _Trace:
    """Collects httpcore trace events to time TCP and TLS set-up."""

    def __init__(self) -> None:
        self.t: dict[str, float] = {}
        self._clock = Stopwatch()

    async def __call__(self, name: str, info: dict[str, Any]) -> None:
        self.t[name] = self._clock.elapsed

    def span_ms(self, start: str, end: str) -> float | None:
        if start in self.t and end in self.t:
            return (self.t[end] - self.t[start]) * 1e3
        return None


class ResponsivenessProvider(Provider):
    name = "rpm"
    title = "Responsiveness (RPM), IETF draft-09; needs --server"
    method = Method(
        name="rpm-draft-09/1",
        transport="https",
        aggregation="RPM from 95% trimmed means of foreign and self probes under load",
    )
    capabilities = frozenset({Capability.RPM, Capability.LOADED_LATENCY, Capability.CUSTOM_SERVER})
    requires = frozenset({Requirement.HTTP2, Requirement.SERVER})

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        interval_s: float = INTERVAL_S,
        deadline_s: float = DEADLINE_S,
        probe_pairs_per_s: float = PROBE_PAIRS_PER_S,
    ) -> None:
        self.transport = transport
        self.interval_s = interval_s
        self.deadline_s = deadline_s
        self.probe_pairs_per_s = probe_pairs_per_s
        self._ssl: ssl.SSLContext | None = None

    def available(self) -> Availability:
        try:
            import h2  # noqa: F401
        except ImportError:
            return Availability(False, "setup_required", "needs the h2 package (httpx[http2])")
        return Availability(True, "ok", "needs --server HOST")

    def _client(self) -> httpx.AsyncClient:
        # One shared TLS context: building a client otherwise reloads the CA
        # bundle, about 0.8 s of CPU each time on Windows, which starved the load
        # when a foreign probe opens a new client ten times a second.
        if self._ssl is None:
            import certifi

            self._ssl = ssl.create_default_context(cafile=certifi.where())
        return httpx.AsyncClient(
            http2=True,
            verify=self._ssl,
            transport=self.transport,
            timeout=httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0),
            headers={"User-Agent": f"speedcheck/{__version__}", "Accept-Encoding": "identity"},
        )

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        if not opts.server:
            raise ProviderSetupRequired(SERVER_HINT)
        clock = Stopwatch()
        url = config_url(opts.server)
        progress(ProgressEvent(self.name, "setup", message="fetching config"))
        async with self._client() as client:
            try:
                response = await client.get(url)
            except httpx.ConnectError as exc:
                raise NoConnectivity(f"could not reach the RPM server: {exc}") from exc
            except httpx.HTTPError as exc:
                raise ProviderUnavailable(f"RPM config request failed: {exc!r}") from exc
            if response.status_code in (403, 429):
                raise ProviderBlocked(f"RPM server answered HTTP {response.status_code}")
            if response.status_code >= 400:
                raise ProviderUnavailable(f"RPM config answered HTTP {response.status_code}")
            urls = parse_config(response.text)

        state = _State(urls=urls)
        budget = DataBudget(opts.max_data_mb)
        try:
            outcome = await self._measure(state, opts, budget, progress)
        finally:
            state.stop.set()
            for load in state.loads:
                if load.task:
                    load.task.cancel()
            for load in state.loads:
                if load.task:
                    with contextlib.suppress(BaseException):
                        await load.task
                with contextlib.suppress(Exception):
                    await load.client.aclose()
        progress(ProgressEvent(self.name, "done"))

        rpm = outcome["rpm"]
        if rpm is None:
            errors = "; ".join(repr(e) for e in state.errors[:3])
            raise ProviderUnavailable("no probe completed" + (f": {errors}" if errors else ""))
        result = SpeedResult(
            provider=self.name,
            method=self.method,
            rpm=round(rpm),
            responsiveness_class=classify(rpm),
            download_mbps=outcome["download_mbps"],
            upload_mbps=outcome["upload_mbps"],
            bytes_received=state.bytes_down,
            bytes_sent=state.bytes_up,
            duration_s=round(clock.elapsed, 3),
            server=ServerInfo(host=httpx.URL(urls["small_download_url"]).host),
            raw={
                "loaded_latency_tm_ms": outcome["loaded_ms"],
                "foreign_rpm": outcome["foreign"],
                "loaded_rpm": outcome["loaded"],
                "goodput_saturated": outcome["goodput_saturated"],
                "responsiveness_stable": outcome["stable"],
                "load_connections": len(state.loads),
                "intervals": state.interval,
                "probes": len(state.probes),
                "parameters": {
                    "interval_s": self.interval_s,
                    "mad": MAD,
                    "sdt": SDT,
                    "trimmed_mean_keep": TRIM_KEEP,
                    "max_connections": MNP,
                    "probe_pairs_per_s": self.probe_pairs_per_s,
                    "deadline_s": self.deadline_s,
                },
            },
        )
        if not outcome["stable"]:
            from ..models import ErrorInfo

            result = result.replace(
                status="partial",
                error=ErrorInfo(
                    "timeout",
                    f"responsiveness did not stabilise within {self.deadline_s:g} s; "
                    "RPM is the value so far",
                ),
            )
        return result

    # --- load ----------------------------------------------------------------------

    async def _add_load(self, state: _State, kind: str, budget: DataBudget) -> None:
        client = self._client()
        load = _Load(client, kind)
        load.task = asyncio.create_task(self._run_load(state, load, budget))
        state.loads.append(load)

    async def _run_load(self, state: _State, load: _Load, budget: DataBudget) -> None:
        try:
            while not state.stop.is_set():
                if load.kind == "download":
                    async with load.client.stream("GET", state.urls["large_download_url"]) as r:
                        if r.status_code >= 400:
                            raise ProviderUnavailable(f"large download answered {r.status_code}")
                        async for chunk in r.aiter_raw():
                            state.bytes_down += len(chunk)
                            budget.add(len(chunk))
                            if state.stop.is_set() or budget.exhausted:
                                return
                else:
                    # The upload URL may only answer once the body ends (Apple's
                    # does), so no read timeout: the run's stop flag ends it.
                    r = await load.client.post(
                        state.urls["upload_url"],
                        content=self._body(state, budget),
                        timeout=httpx.Timeout(10.0, read=None),
                    )
                    if r.status_code >= 400:
                        raise ProviderUnavailable(f"upload answered {r.status_code}")
                if budget.exhausted:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the draft aborts on a failed load connection
            state.errors.append(exc)
            state.stop.set()

    async def _body(self, state: _State, budget: DataBudget) -> AsyncIterator[bytes]:
        block = bytes(UPLOAD_BLOCK)
        while not state.stop.is_set() and not budget.exhausted:
            yield block
            state.bytes_up += len(block)
            budget.add(len(block))
            await asyncio.sleep(0)

    # --- probes --------------------------------------------------------------------

    async def _foreign(self, state: _State, probe: _Probe) -> None:
        trace = _Trace()
        async with self._client() as client:
            response = await client.get(
                state.urls["small_download_url"], extensions={"trace": trace}
            )
            await response.aread()
            end = trace._clock.elapsed
            probe.tcp_ms = trace.span_ms(
                "connection.connect_tcp.started", "connection.connect_tcp.complete"
            )
            tls = trace.span_ms("connection.start_tls.started", "connection.start_tls.complete")
            if tls is not None:
                # Normalise to one round trip: TLS 1.3 takes one, TLS 1.2 two.
                version = None
                stream = response.extensions.get("network_stream")
                with contextlib.suppress(Exception):
                    version = stream.get_extra_info("ssl_object").version()  # type: ignore[union-attr]
                probe.tls_ms = tls / (2 if version == "TLSv1.2" else 1)
            start = next(
                (
                    trace.t[k]
                    for k in (
                        "http2.send_request_headers.started",
                        "http11.send_request_headers.started",
                    )
                    if k in trace.t
                ),
                None,
            )
            probe.http_f_ms = (end - start) * 1e3 if start is not None else None

    async def _self(self, state: _State, probe: _Probe) -> None:
        live = [load for load in state.loads if load.task and not load.task.done()]
        if not live:
            return
        load = random.choice(live)
        clock = Stopwatch()
        response = await load.client.get(state.urls["small_download_url"])
        await response.aread()
        probe.http_l_ms = clock.elapsed * 1e3

    async def _probe_pair(self, state: _State) -> None:
        probe = _Probe(interval=state.interval)
        state.probes.append(probe)
        results = await asyncio.gather(
            self._foreign(state, probe), self._self(state, probe), return_exceptions=True
        )
        for r in results:
            if isinstance(r, Exception):
                state.errors.append(r)

    async def _prober(self, state: _State) -> None:
        tasks: set[asyncio.Task[None]] = set()
        try:
            while not state.stop.is_set():
                task = asyncio.create_task(self._probe_pair(state))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(state.stop.wait(), 1 / self.probe_pairs_per_s)
        finally:
            for task in tasks:
                task.cancel()

    # --- the algorithm -------------------------------------------------------------

    def _window(self, state: _State) -> dict[str, float | None]:
        recent = [p for p in state.probes if p.interval > state.interval - MAD]

        def col(name: str) -> list[float]:
            return [v for p in recent if (v := getattr(p, name)) is not None]

        return rpm_from(col("tcp_ms"), col("tls_ms"), col("http_f_ms"), col("http_l_ms"))

    async def _measure(
        self,
        state: _State,
        opts: RunOptions,
        budget: DataBudget,
        progress: ProgressCallback,
    ) -> dict[str, Any]:
        clock = Stopwatch()
        for _ in range(INP):
            await self._add_load(state, "download", budget)
            await self._add_load(state, "upload", budget)
        prober = asyncio.create_task(self._prober(state))

        goodput_avgs: list[float] = []
        rpm_values: list[float] = []
        per_interval_bytes: list[tuple[int, int]] = []
        saturated = stable = False
        last_down = last_up = 0
        window: dict[str, float | None] = {
            "rpm": None,
            "foreign": None,
            "loaded": None,
            "loaded_ms": None,
        }
        down_mbps = up_mbps = None
        try:
            while clock.elapsed < self.deadline_s and not state.stop.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(state.stop.wait(), self.interval_s)
                state.interval += 1
                per_interval_bytes.append((state.bytes_down - last_down, state.bytes_up - last_up))
                last_down, last_up = state.bytes_down, state.bytes_up

                recent = per_interval_bytes[-MAD:]
                span = len(recent) * self.interval_s
                down_mbps = mbps(sum(b[0] for b in recent), span)
                up_mbps = mbps(sum(b[1] for b in recent), span)
                goodput_avgs.append((down_mbps or 0) + (up_mbps or 0))

                window = self._window(state)
                if window["rpm"] is not None:
                    rpm_values.append(window["rpm"])
                progress(
                    ProgressEvent(
                        self.name,
                        "responsiveness" if saturated else "ramp-up",
                        mbps=down_mbps,
                        fraction=min(clock.elapsed / self.deadline_s, 1.0),
                        message=None if window["rpm"] is None else f"{window['rpm']:.0f} RPM",
                    )
                )
                if not saturated:
                    if is_stable(goodput_avgs) or len(state.loads) >= MNP:
                        saturated = True
                    else:
                        for _ in range(INC):
                            await self._add_load(state, "download", budget)
                            await self._add_load(state, "upload", budget)
                elif is_stable(rpm_values):
                    stable = True
                    break
                if budget.exhausted:
                    break
        finally:
            state.stop.set()
            prober.cancel()
            with contextlib.suppress(BaseException):
                await prober

        if state.errors and not rpm_values and not state.probes:
            raise ProviderUnavailable(f"RPM test failed: {state.errors[0]!r}")
        return {
            **window,
            "download_mbps": None if down_mbps is None else round(down_mbps, 2),
            "upload_mbps": None if up_mbps is None else round(up_mbps, 2),
            "goodput_saturated": saturated,
            "stable": stable,
            "loaded_ms": None if window["loaded_ms"] is None else round(window["loaded_ms"], 2),
        }
