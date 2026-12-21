"""M-Lab NDT7 (speed.measurementlab.net), implemented from the ndt7 protocol spec v0.11.

* Locate v2 returns several servers with ``wss://`` URLs that already carry
  access tokens; they are used exactly as returned, falling through the list.
* Subprotocol ``net.measurementlab.ndt.v7``; tests last up to 10 s and the
  server may close at 13 s, so each direction has a 15 s client deadline.
* Text messages are JSON measurements; ``TCPInfo.MinRTT`` (microseconds) gives
  idle latency and ``BytesRetrans / BytesSent`` the TCP retransmit ratio.
* Upload messages start at 8 KiB and double while smaller than 1/16 of the
  bytes queued so far, up to 16 MiB. Clients must accept 16 MiB messages.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI
from websockets.typing import Subprotocol

from .. import __version__
from ..errors import NoConnectivity, ProviderTimeout, ProviderUnavailable
from ..models import Method, ServerInfo, SpeedResult
from ..timing import DataBudget, Stopwatch, mbps
from .base import Capability, ProgressCallback, ProgressEvent, Provider, RunOptions, no_progress

LOCATE_URL = "https://locate.measurementlab.net/v2/nearest/ndt/ndt7"
SUBPROTOCOL = Subprotocol("net.measurementlab.ndt.v7")
MAX_MESSAGE = 1 << 24
MIN_UPLOAD_MESSAGE = 1 << 13
TEST_SECONDS = 10.0
DIRECTION_DEADLINE_S = 15.0
DOWNLOAD_KEY = "wss:///ndt/v7/download"
UPLOAD_KEY = "wss:///ndt/v7/upload"


def next_message_size(current: int, total_queued: int) -> int:
    """ndt7 upload scaling: double while below 1/16 of bytes queued, cap 16 MiB."""
    if current >= MAX_MESSAGE or current >= total_queued / 16:
        return current
    return current * 2


@dataclass
class DirectionResult:
    num_bytes: int = 0
    elapsed_s: float = 0.0
    measurements: list[dict[str, Any]] = field(default_factory=list)

    def tcpinfo(self) -> list[dict[str, Any]]:
        return [m["TCPInfo"] for m in self.measurements if isinstance(m.get("TCPInfo"), dict)]

    def last_appinfo(self) -> dict[str, Any] | None:
        for m in reversed(self.measurements):
            if isinstance(m.get("AppInfo"), dict):
                return m["AppInfo"]
        return None


def summarize_download(d: DirectionResult) -> dict[str, float | None]:
    infos = d.tcpinfo()
    min_rtts = [i["MinRTT"] for i in infos if i.get("MinRTT")]
    last = infos[-1] if infos else {}
    sent, retrans = last.get("BytesSent"), last.get("BytesRetrans")
    return {
        "download_mbps": mbps(d.num_bytes, d.elapsed_s),
        "min_rtt_ms": min(min_rtts) / 1e3 if min_rtts else None,
        "retransmit_pct": (retrans / sent * 100) if sent and retrans is not None else None,
    }


def summarize_upload(d: DirectionResult) -> float | None:
    """Prefer the server's count of bytes received; fall back to bytes sent."""
    app = d.last_appinfo()
    if app and app.get("NumBytes") and app.get("ElapsedTime"):
        return mbps(app["NumBytes"], app["ElapsedTime"] / 1e6)
    if d.num_bytes == 0:
        return None
    return mbps(d.num_bytes, d.elapsed_s)


class MLabNdt7Provider(Provider):
    name = "mlab"
    title = "M-Lab NDT7 (speed.measurementlab.net)"
    method = Method(
        name="ndt7/0.11",
        transport="wss",
        aggregation="mean over a 10 s test; latency = TCPInfo MinRTT",
        streams_down=1,
        streams_up=1,
    )
    capabilities = frozenset(
        {
            Capability.DOWNLOAD,
            Capability.UPLOAD,
            Capability.IDLE_LATENCY,
            Capability.TCP_RETRANSMITS,
        }
    )

    def __init__(
        self,
        locate_url: str = LOCATE_URL,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        test_seconds: float = TEST_SECONDS,
    ) -> None:
        self.locate_url = locate_url
        self.transport = transport
        self.test_seconds = test_seconds
        self._budget = DataBudget(None)

    async def locate(self) -> list[dict[str, Any]]:
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=10.0,
                headers={"User-Agent": f"speedcheck/{__version__}"},
            ) as client:
                response = await client.get(self.locate_url)
        except httpx.ConnectError as exc:
            raise NoConnectivity(f"could not reach the M-Lab Locate API: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"M-Lab Locate API failed: {exc!r}") from exc
        if response.status_code >= 400:
            raise ProviderUnavailable(f"M-Lab Locate API answered HTTP {response.status_code}")
        results = response.json().get("results") or []
        servers = [r for r in results if DOWNLOAD_KEY in r.get("urls", {})]
        if not servers:
            raise ProviderUnavailable("M-Lab Locate API returned no ndt7 servers")
        return servers

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        clock = Stopwatch()
        progress(ProgressEvent(self.name, "setup", message="locating"))
        self._budget = DataBudget(opts.max_data_mb)
        servers = await self.locate()

        errors: list[str] = []
        for server in servers:
            try:
                return await self._run_server(server, opts, progress, clock)
            except (OSError, InvalidHandshake, InvalidURI, TimeoutError) as exc:
                # Handshake failed: try the next located server.
                errors.append(f"{server.get('machine', '?')}: {exc!r}")
        raise ProviderUnavailable("every located M-Lab server failed: " + "; ".join(errors))

    async def _run_server(
        self,
        server: dict[str, Any],
        opts: RunOptions,
        progress: ProgressCallback,
        clock: Stopwatch,
    ) -> SpeedResult:
        urls = server["urls"]
        down = up = None
        if opts.download:
            down = await self._direction(urls[DOWNLOAD_KEY], self._download, progress, "download")
        if opts.upload and UPLOAD_KEY in urls and not self._budget.exhausted:
            # The server was reachable for download; failures from here on are
            # reported, not retried on another server.
            try:
                up = await self._direction(urls[UPLOAD_KEY], self._upload, progress, "upload")
            except (OSError, InvalidHandshake) as exc:
                raise ProviderUnavailable(f"M-Lab upload failed: {exc!r}") from exc

        summary = summarize_download(down) if down else {}
        location = server.get("location") or {}
        progress(ProgressEvent(self.name, "done"))
        dl = summary.get("download_mbps")
        ul = summarize_upload(up) if up else None
        rtt = summary.get("min_rtt_ms")
        rtx = summary.get("retransmit_pct")
        return SpeedResult(
            provider=self.name,
            method=self.method,
            download_mbps=None if dl is None else round(dl, 2),
            upload_mbps=None if ul is None else round(ul, 2),
            latency_idle_ms=None if rtt is None else round(rtt, 2),
            tcp_retransmit_pct=None if rtx is None else round(rtx, 3),
            bytes_received=down.num_bytes if down else 0,
            bytes_sent=up.num_bytes if up else 0,
            duration_s=round(clock.elapsed, 3),
            server=ServerInfo(
                name=server.get("machine"),
                host=server.get("machine"),
                city=location.get("city"),
                country=location.get("country"),
            ),
            raw={
                "data_cap_reached": self._budget.exhausted
                or (self._budget.limit is not None and not self._budget.allows(MIN_UPLOAD_MESSAGE)),
                "download_last": down.measurements[-1] if down and down.measurements else None,
                "upload_last": up.measurements[-1] if up and up.measurements else None,
            },
        )

    async def _direction(
        self,
        url: str,
        body: Callable[
            [ClientConnection, DirectionResult, Stopwatch, ProgressCallback], Awaitable[None]
        ],
        progress: ProgressCallback,
        phase: str,
    ) -> DirectionResult:
        result = DirectionResult()
        async with connect(
            url,
            subprotocols=[SUBPROTOCOL],
            max_size=MAX_MESSAGE,
            open_timeout=10,
            user_agent_header=f"speedcheck/{__version__}",
        ) as ws:
            clock = Stopwatch()
            try:
                async with asyncio.timeout(DIRECTION_DEADLINE_S):
                    await body(ws, result, clock, progress)
            except TimeoutError as exc:
                if result.num_bytes == 0:
                    raise ProviderTimeout(f"M-Lab {phase} produced no data") from exc
            result.elapsed_s = clock.elapsed
        return result

    async def _download(
        self,
        ws: ClientConnection,
        result: DirectionResult,
        clock: Stopwatch,
        progress: ProgressCallback,
    ) -> None:
        last_report = 0.0
        try:
            async for message in ws:
                if isinstance(message, bytes):
                    result.num_bytes += len(message)
                    self._budget.add(len(message))
                    if self._budget.exhausted:
                        await ws.close()  # --max-data reached: end the test early
                        break
                else:
                    with contextlib.suppress(ValueError):
                        result.measurements.append(json.loads(message))
                if clock.elapsed - last_report >= 0.25:
                    last_report = clock.elapsed
                    progress(
                        ProgressEvent(
                            self.name,
                            "download",
                            mbps=mbps(result.num_bytes, clock.elapsed),
                            fraction=min(clock.elapsed / self.test_seconds, 1.0),
                        )
                    )
        except ConnectionClosed:
            pass

    async def _upload(
        self,
        ws: ClientConnection,
        result: DirectionResult,
        clock: Stopwatch,
        progress: ProgressCallback,
    ) -> None:
        async def reader() -> None:
            with contextlib.suppress(ConnectionClosed):
                async for message in ws:
                    if isinstance(message, str):
                        with contextlib.suppress(ValueError):
                            result.measurements.append(json.loads(message))

        read_task = asyncio.create_task(reader())
        size = MIN_UPLOAD_MESSAGE
        payload = bytes(size)
        last_report = 0.0
        try:
            while clock.elapsed < self.test_seconds and self._budget.allows(size):
                await ws.send(payload)
                result.num_bytes += size
                self._budget.add(size)
                new_size = next_message_size(size, result.num_bytes)
                if new_size != size:
                    size = new_size
                    payload = bytes(size)
                if clock.elapsed - last_report >= 0.25:
                    last_report = clock.elapsed
                    progress(
                        ProgressEvent(
                            self.name,
                            "upload",
                            mbps=mbps(result.num_bytes, clock.elapsed),
                            fraction=min(clock.elapsed / self.test_seconds, 1.0),
                        )
                    )
            await ws.close()
        except ConnectionClosed:
            pass
        finally:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(read_task, timeout=3)
            read_task.cancel()
