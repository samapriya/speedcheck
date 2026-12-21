"""LibreSpeed provider against a fake backend (httpx.MockTransport)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from speedcheck.errors import NoConnectivity, ProviderBlocked, ProviderUnavailable
from speedcheck.providers.base import RunOptions
from speedcheck.providers.librespeed import LibreSpeedProvider, Server
from speedcheck.timing import DataBudget

LIST = [
    {
        "id": 1,
        "name": "Far (sponsor)",
        "server": "https://far.example/backend",
        "dlURL": "garbage.php",
        "ulURL": "empty.php",
        "pingURL": "empty.php",
        "getIpURL": "getIP.php",
        "sponsorName": "Far Inc",
    },
    {
        "id": 2,
        "name": "Near",
        "server": "https://near.example/",
        "dlURL": "backend/garbage.php",
        "ulURL": "backend/empty.php",
        "pingURL": "backend/empty.php",
        "getIpURL": "backend/getIP.php",
    },
    {"id": 3, "name": "Dead", "server": "https://dead.example"},
]


def backend(*, delays=None, status=None, chunk=64 * 1024):
    """Fake LibreSpeed backends. ``delays[host]`` is the ping delay in seconds."""
    delays = delays or {"far.example": 0.08, "near.example": 0.005}
    log: list[tuple[str, str, int]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "list.example":
            return httpx.Response(200, json=LIST)
        if host == "dead.example":
            raise httpx.ConnectError("refused")
        code = (status or {}).get(path, 200)
        if path.endswith("getIP.php"):
            return httpx.Response(
                code, json={"processedString": "192.0.2.7 - Test ISP", "rawIspInfo": ""}
            )
        if path.endswith("garbage.php"):
            log.append((host, "download", int(request.url.params["ckSize"])))

            async def body():
                for _ in range(4):
                    await asyncio.sleep(0.002)
                    yield b"\0" * (chunk // 4)

            return httpx.Response(code, content=body())
        if path.endswith("empty.php") and request.method == "POST":
            body = await request.aread()
            log.append((host, "upload", len(body)))
            return httpx.Response(code)
        if path.endswith("empty.php"):
            await asyncio.sleep(delays.get(host, 0))
            return httpx.Response(code)
        return httpx.Response(404)

    return httpx.MockTransport(handler), log


def provider(transport, **kw):
    return LibreSpeedProvider(
        "https://list.example/servers.php",
        transport=transport,
        test_seconds=kw.pop("test_seconds", 0.4),
        download_grace_s=0.05,
        upload_grace_s=0.05,
        stream_delay_s=0.01,
        **kw,
    )


def run(coro):
    return asyncio.run(coro)


def test_server_urls_join_paths():
    far = Server.from_entry(LIST[0])
    near = Server.from_entry(LIST[1])
    assert far.url(far.dl) == "https://far.example/backend/garbage.php"
    assert near.url(near.ul) == "https://near.example/backend/empty.php"
    custom = Server.custom("speed.lan:8080/librespeed")
    assert custom.url(custom.dl) == "https://speed.lan:8080/librespeed/garbage.php"
    assert Server.custom("http://10.0.0.2").url("empty.php") == "http://10.0.0.2/empty.php"


def test_picks_lowest_ping_and_measures_both_directions():
    transport, log = backend()
    events = []
    result = run(provider(transport).run(RunOptions(), events.append))
    assert result.ok, result.error
    assert result.server.name == "Near"
    assert result.client.ip == "192.0.2.7" and result.client.ip_version == 4
    assert result.download_mbps and result.download_mbps > 0
    assert result.upload_mbps and result.upload_mbps > 0
    assert result.latency_idle_ms is not None and result.latency_idle_ms < 80
    assert len(result.raw["pings_ms"]) == 10
    assert {h for h, kind, _ in log} == {"near.example"}  # no transfers to the far server
    downloads = [entry for entry in log if entry[1] == "download"]
    assert downloads and all(entry[2] == 100 for entry in downloads)
    assert result.bytes_received > 0 and result.bytes_sent > 0
    assert {"setup", "latency", "download", "upload", "done"} <= {e.phase for e in events}


def test_download_speed_ignores_the_time_spent_uploading():
    # The download clock used to keep running through the upload test, which
    # halved the reported speed.
    transport, _ = backend()
    seconds = 0.4
    result = run(provider(transport, test_seconds=seconds).run(RunOptions()))
    average = result.bytes_received * 8 / seconds / 1e6
    assert result.download_mbps > 0.75 * average


def test_custom_server_skips_the_list():
    transport, _ = backend()
    result = run(
        provider(transport).run(RunOptions(server="https://near.example/backend/", upload=False))
    )
    assert result.ok and result.server.host == "near.example"
    assert result.upload_mbps is None and result.bytes_sent == 0


def test_data_cap_stops_early_and_is_reported():
    transport, _ = backend()
    result = run(
        provider(transport, test_seconds=5).run(
            RunOptions(server="https://near.example/backend/", max_data_mb=0.5)
        )
    )
    assert result.raw["data_cap_reached"] is True
    assert result.duration_s < 4
    assert result.bytes_received <= 0.5e6 + 6 * 64 * 1024  # within one chunk per stream
    assert result.upload_mbps is None  # nothing left for upload


def test_blocked_transfer_raises_quickly():
    transport, _ = backend(status={"/backend/garbage.php": 403})
    with pytest.raises(ProviderBlocked):
        run(
            provider(transport, test_seconds=5).run(
                RunOptions(server="https://near.example/backend/", upload=False)
            )
        )


def test_list_failures():
    def handler(request):
        return httpx.Response(200, json=[])

    with pytest.raises(ProviderUnavailable, match="empty"):
        run(provider(httpx.MockTransport(handler)).run(RunOptions()))

    def bad_json(request):
        return httpx.Response(200, text="<html>")

    with pytest.raises(ProviderUnavailable, match="JSON"):
        run(provider(httpx.MockTransport(bad_json)).run(RunOptions()))

    def offline(request):
        raise httpx.ConnectError("offline")

    with pytest.raises(NoConnectivity):
        run(provider(httpx.MockTransport(offline)).run(RunOptions()))


def test_no_server_answers():
    transport, _ = backend(status={"/backend/empty.php": 500, "/empty.php": 500})
    with pytest.raises(ProviderUnavailable, match="no LibreSpeed server"):
        run(provider(transport).run(RunOptions()))


def test_data_budget():
    b = DataBudget(1)
    assert b.allows(1_000_000) and not b.allows(1_000_001)
    b.add(1_000_000)
    assert b.exhausted
    assert DataBudget(None).allows(10**15) and not DataBudget(None).exhausted
