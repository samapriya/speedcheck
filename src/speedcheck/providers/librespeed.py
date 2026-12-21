"""LibreSpeed: public servers, or your own instance with ``--server URL``.

Protocol (LibreSpeed doc.md and the librespeed-cli source):

* download: ``GET <server>/<dlURL>?ckSize=<MB>`` streams incompressible data;
* upload: ``POST <server>/<ulURL>``, body discarded;
* ping: ``GET <server>/<pingURL>`` (an empty response), timed over HTTP;
* ``getIP.php`` without ``isp`` returns the client IP only, so the backend
  does not forward the IP to a third-party ISP lookup.

Defaults follow the reference web client: 6 download and 3 upload streams,
started 300 ms apart, 15 s per direction, with the first 1.5 s (download)
and 3 s (upload) discarded as TCP ramp-up. No overhead factor is applied
(the web client multiplies by 1.06); that is recorded in ``Method``.

The default public server list is librespeed.org's ``servers.php``; the
server with the lowest HTTP ping wins.
"""

from __future__ import annotations

import asyncio
import contextlib
import posixpath
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .. import __version__
from ..errors import (
    NoConnectivity,
    ProviderBlocked,
    ProviderTimeout,
    ProviderUnavailable,
)
from ..models import ClientInfo, Method, ServerInfo, SpeedResult
from ..timing import DataBudget, Stopwatch, jitter, loaded_latency, mbps, median
from .base import Capability, ProgressCallback, ProgressEvent, Provider, RunOptions, no_progress

SERVER_LIST_URL = "https://librespeed.org/backend-servers/servers.php"
DOWNLOAD_STREAMS = 6
UPLOAD_STREAMS = 3
STREAM_DELAY_S = 0.3
TEST_SECONDS = 15.0
DOWNLOAD_GRACE_S = 1.5
UPLOAD_GRACE_S = 3.0
PING_COUNT = 10
CHUNK_MB = 100
UPLOAD_CHUNK = 64 * 1024
UPLOAD_REQUEST_BYTES = 20 * 1024 * 1024
SELECTION_PINGS = 3
SELECTION_CONCURRENCY = 10
SHORTLIST_SIZE = 5
LOADED_PROBE_INTERVAL_S = 0.4
LOADED_MAX_POINTS = 20
SHORTLIST_TIMEOUT_S = 2.0


@dataclass(frozen=True, slots=True)
class Server:
    name: str
    base: str  # e.g. "https://ams.speedtest.example.net/backend"
    dl: str = "garbage.php"
    ul: str = "empty.php"
    ping: str = "empty.php"
    get_ip: str = "getIP.php"
    sponsor: str | None = None

    def url(self, rel: str) -> str:
        parts = urlsplit(self.base)
        path = posixpath.join(parts.path or "/", rel)
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))

    @classmethod
    def from_entry(cls, entry: dict[str, Any]) -> Server:
        return cls(
            name=str(entry.get("name") or entry.get("server")),
            base=str(entry["server"]),
            dl=entry.get("dlURL") or "garbage.php",
            ul=entry.get("ulURL") or "empty.php",
            ping=entry.get("pingURL") or "empty.php",
            get_ip=entry.get("getIpURL") or "getIP.php",
            sponsor=entry.get("sponsorName"),
        )

    @classmethod
    def custom(cls, url: str) -> Server:
        if "://" not in url:
            url = "https://" + url
        return cls(name=urlsplit(url).netloc, base=url.rstrip("/") + "/")


@dataclass
class _Transfer:
    total: int = 0  # every byte moved
    counted: int = 0  # bytes after the grace period
    counted_since: float | None = None


@dataclass
class _Phase:
    clock: Stopwatch = field(default_factory=Stopwatch)
    xfer: _Transfer = field(default_factory=_Transfer)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    loaded: list[float] = field(default_factory=list)  # ping ms while loaded
    ended_s: float | None = None  # clock reading when the transfer stopped


def _check(response: httpx.Response, what: str) -> None:
    if response.status_code in (403, 429):
        raise ProviderBlocked(f"LibreSpeed {what} answered HTTP {response.status_code}")
    if response.status_code >= 400:
        raise ProviderUnavailable(f"LibreSpeed {what} answered HTTP {response.status_code}")


class LibreSpeedProvider(Provider):
    name = "librespeed"
    title = "LibreSpeed (public servers, or your own with --server URL)"
    method = Method(
        name="librespeed-http/1",
        transport="https",
        aggregation="bytes after ramp-up / time, 15 s per direction; latency = median HTTP ping",
        streams_down=DOWNLOAD_STREAMS,
        streams_up=UPLOAD_STREAMS,
    )
    capabilities = frozenset(
        {
            Capability.DOWNLOAD,
            Capability.UPLOAD,
            Capability.IDLE_LATENCY,
            Capability.JITTER,
            Capability.LOADED_LATENCY,
            Capability.CUSTOM_SERVER,
        }
    )

    def __init__(
        self,
        server_list_url: str = SERVER_LIST_URL,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        test_seconds: float = TEST_SECONDS,
        download_grace_s: float = DOWNLOAD_GRACE_S,
        upload_grace_s: float = UPLOAD_GRACE_S,
        stream_delay_s: float = STREAM_DELAY_S,
    ) -> None:
        self.server_list_url = server_list_url
        self.transport = transport
        self.test_seconds = test_seconds
        self.download_grace_s = download_grace_s
        self.upload_grace_s = upload_grace_s
        self.stream_delay_s = stream_delay_s
        self._probe_client: httpx.AsyncClient | None = None

    def _client(self, opts: RunOptions) -> httpx.AsyncClient:
        transport = self.transport
        if transport is None and opts.ip_version is not None:
            local = "0.0.0.0" if opts.ip_version == 4 else "::"
            transport = httpx.AsyncHTTPTransport(local_address=local)
        return httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=15.0, pool=5.0),
            headers={"User-Agent": f"speedcheck/{__version__}", "Accept-Encoding": "identity"},
            follow_redirects=True,
            # Enough connections to keep every candidate server warm during selection.
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=64),
        )

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        clock = Stopwatch()
        budget = DataBudget(opts.max_data_mb)
        try:
            async with self._client(opts) as client, self._client(opts) as probe_client:
                self._probe_client = probe_client
                progress(ProgressEvent(self.name, "setup", message="choosing a server"))
                if opts.server:
                    server = Server.custom(opts.server)
                else:
                    server = await self._choose(client, await self._server_list(client))
                ip = await self._client_ip(client, server)
                pings = await self._pings(client, server, PING_COUNT)
                progress(ProgressEvent(self.name, "latency"))
                down = up = None
                if opts.download:
                    down = await self._phase(
                        client,
                        server,
                        "download",
                        DOWNLOAD_STREAMS,
                        self.download_grace_s,
                        budget,
                        progress,
                    )
                if opts.upload and not budget.exhausted:
                    up = await self._phase(
                        client,
                        server,
                        "upload",
                        UPLOAD_STREAMS,
                        self.upload_grace_s,
                        budget,
                        progress,
                    )
        except (ProviderBlocked, ProviderUnavailable, NoConnectivity, ProviderTimeout):
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"LibreSpeed request timed out: {exc!r}") from exc
        except httpx.ConnectError as exc:
            raise ProviderUnavailable(f"could not connect to the LibreSpeed server: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"LibreSpeed request failed: {exc!r}") from exc

        progress(ProgressEvent(self.name, "done"))

        def speed(p: _Phase | None) -> float | None:
            if p is None or p.xfer.counted_since is None or p.ended_s is None:
                return None
            # Not p.clock.elapsed: by now it also covers the other direction's test.
            value = mbps(p.xfer.counted, p.ended_s - p.xfer.counted_since)
            return None if value is None else round(value, 2)

        lat = median(pings)
        jit = jitter(pings)
        loaded = loaded_latency(lat, down.loaded if down else [], up.loaded if up else [])
        result = SpeedResult(
            provider=self.name,
            method=self.method,
            download_mbps=speed(down),
            upload_mbps=speed(up),
            latency_idle_ms=None if lat is None else round(lat, 2),
            jitter_ms=None if jit is None else round(jit, 2),
            latency_loaded_down_ms=loaded["latency_loaded_down_ms"],
            latency_loaded_up_ms=loaded["latency_loaded_up_ms"],
            latency_loaded_p95_ms=loaded["latency_loaded_p95_ms"],
            bytes_received=down.xfer.total if down else 0,
            bytes_sent=up.xfer.total if up else 0,
            duration_s=round(clock.elapsed, 3),
            server=ServerInfo(name=server.name, host=urlsplit(server.base).netloc),
            client=ClientInfo(ip=ip, ip_version=None if not ip else (6 if ":" in ip else 4)),
            raw={
                "server_url": server.base,
                "sponsor": server.sponsor,
                "pings_ms": [round(p, 2) for p in pings],
                "data_cap_reached": budget.exhausted,
                "loaded_latency_increase_ms": {
                    "median_minus_idle": loaded["increase_median_ms"],
                    "p95_minus_idle": loaded["increase_p95_ms"],
                },
            },
        )
        return result

    # --- server selection ----------------------------------------------------------

    async def _server_list(self, client: httpx.AsyncClient) -> list[Server]:
        try:
            response = await client.get(self.server_list_url)
        except httpx.ConnectError as exc:
            raise NoConnectivity(f"could not fetch the LibreSpeed server list: {exc}") from exc
        _check(response, "server list")
        try:
            entries = response.json()
            servers = [Server.from_entry(e) for e in entries if e.get("server")]
        except (ValueError, AttributeError, TypeError) as exc:
            raise ProviderUnavailable("the LibreSpeed server list is not valid JSON") from exc
        if not servers:
            raise ProviderUnavailable("the LibreSpeed server list is empty")
        return servers

    async def _choose(self, client: httpx.AsyncClient, servers: list[Server]) -> Server:
        """Lowest minimum HTTP ping wins.

        Timing many servers concurrently is wrong in Python: TLS handshakes for
        other servers hold the event loop and inflate every sample. So connections are
        opened in parallel, untimed, and then each warm server is timed alone.
        """
        sem = asyncio.Semaphore(SELECTION_CONCURRENCY)

        async def first_contact(server: Server) -> tuple[float, Server] | None:
            async with sem:
                clock = Stopwatch()
                try:
                    async with asyncio.timeout(SHORTLIST_TIMEOUT_S):
                        response = await client.get(server.url(server.ping))
                except Exception:
                    return None
                if response.status_code >= 400:
                    return None
                return clock.elapsed, server

        # Round 1, in parallel: connection set-up time. Inflated by concurrency,
        # but good enough to rank, and it drops dead servers quickly.
        contacts = [r for r in await asyncio.gather(*(first_contact(s) for s in servers)) if r]
        contacts.sort(key=lambda pair: pair[0])

        # Round 2, one server at a time: real pings for the shortlist only.
        timed: list[tuple[float, Server]] = []
        for _, server in contacts[:SHORTLIST_SIZE]:
            try:
                async with asyncio.timeout(3):
                    pings = await self._pings(client, server, SELECTION_PINGS)
            except Exception:
                continue
            if pings:
                timed.append((min(pings), server))
        if not timed:
            raise ProviderUnavailable("no LibreSpeed server answered a ping")
        return min(timed, key=lambda pair: pair[0])[1]

    async def _pings(
        self, client: httpx.AsyncClient, server: Server, count: int, *, warm: bool = False
    ) -> list[float]:
        """HTTP ping times in ms. Unless the connection is already warm, the
        first request (connection set-up) is sent but not counted."""
        samples: list[float] = []
        for _ in range(count if warm else count + 1):
            clock = Stopwatch()
            response = await client.get(server.url(server.ping))
            elapsed = clock.elapsed * 1e3
            _check(response, "ping")
            samples.append(elapsed)
        return samples if warm else samples[1:]

    async def _client_ip(self, client: httpx.AsyncClient, server: Server) -> str | None:
        with contextlib.suppress(httpx.HTTPError, ValueError):
            response = await client.get(server.url(server.get_ip))
            if response.status_code == 200:
                text = response.text.strip()
                if text.startswith("{"):
                    return str(response.json().get("processedString", "")).split(" ")[0] or None
                return text.split(" ")[0] or None
        return None

    # --- transfers -----------------------------------------------------------------

    async def _phase(
        self,
        client: httpx.AsyncClient,
        server: Server,
        kind: str,
        streams: int,
        grace_s: float,
        budget: DataBudget,
        progress: ProgressCallback,
    ) -> _Phase:
        phase = _Phase()

        def account(n: int) -> None:
            phase.xfer.total += n
            budget.add(n)
            if phase.clock.elapsed >= grace_s:
                if phase.xfer.counted_since is None:
                    phase.xfer.counted_since = phase.clock.elapsed
                else:
                    phase.xfer.counted += n
            if budget.exhausted:
                phase.stop.set()

        async def download_worker() -> None:
            while not phase.stop.is_set():
                async with client.stream(
                    "GET", server.url(server.dl), params={"ckSize": CHUNK_MB}
                ) as response:
                    _check(response, "download")
                    async for chunk in response.aiter_raw():
                        account(len(chunk))
                        if phase.stop.is_set():
                            break
                        await asyncio.sleep(0)

        async def upload_body() -> AsyncIterator[bytes]:
            block = bytes(UPLOAD_CHUNK)
            sent = 0
            while sent < UPLOAD_REQUEST_BYTES and not phase.stop.is_set():
                yield block
                sent += len(block)
                account(len(block))
                # Give timers and other streams a turn even if the transport
                # never blocks (e.g. a fast local server).
                await asyncio.sleep(0)

        async def upload_worker() -> None:
            while not phase.stop.is_set():
                response = await client.post(server.url(server.ul), content=upload_body())
                _check(response, "upload")

        worker = download_worker if kind == "download" else upload_worker

        async def staggered(i: int) -> None:
            await asyncio.sleep(i * self.stream_delay_s)
            await worker()

        async def reporter() -> None:
            while not phase.stop.is_set():
                await asyncio.sleep(0.25)
                since = phase.xfer.counted_since
                rate = (
                    mbps(phase.xfer.counted, phase.clock.elapsed - since)
                    if since is not None
                    else None
                )
                progress(
                    ProgressEvent(
                        self.name,
                        kind,
                        mbps=rate,
                        fraction=min(phase.clock.elapsed / self.test_seconds, 1.0),
                    )
                )

        workers = [asyncio.create_task(staggered(i)) for i in range(streams)]

        async def loaded_prober() -> None:
            # Ping on a separate connection every 400 ms once ramp-up is over;
            # keep the latest 20 (same rules as the Cloudflare engine).
            probe_client = self._probe_client
            if probe_client is None:
                return
            while not phase.stop.is_set():
                await asyncio.sleep(LOADED_PROBE_INTERVAL_S)
                if phase.stop.is_set() or phase.clock.elapsed < grace_s:
                    continue
                clock = Stopwatch()
                try:
                    response = await probe_client.get(server.url(server.ping))
                except httpx.HTTPError:
                    continue
                if response.status_code < 400 and not phase.stop.is_set():
                    phase.loaded.append(clock.elapsed * 1e3)
                    del phase.loaded[:-LOADED_MAX_POINTS]

        helpers = [
            asyncio.create_task(reporter()),
            asyncio.create_task(phase.stop.wait()),
            asyncio.create_task(loaded_prober()),
        ]
        try:
            # Ends at the test duration, at the data cap, or when every worker
            # has died (for example, the server refused the transfer).
            all_workers: asyncio.Future[Any] = asyncio.gather(*workers, return_exceptions=True)
            await asyncio.wait(
                [all_workers, helpers[1]],
                timeout=self.test_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            phase.stop.set()
            phase.ended_s = phase.clock.elapsed
            await asyncio.wait(workers, timeout=5)
            errors = [
                t.exception() for t in workers if t.done() and not t.cancelled() and t.exception()
            ]
            if errors and phase.xfer.total == 0:
                raise errors[0]  # type: ignore[misc]
        finally:
            for task in (*workers, *helpers):
                task.cancel()
            with contextlib.suppress(BaseException):
                await all_workers
        return phase
