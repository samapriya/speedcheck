"""Datacenter test-file provider against fake file servers (httpx.MockTransport)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from speedcheck.errors import NoConnectivity, ProviderBlocked, ProviderUnavailable
from speedcheck.providers.base import RunOptions
from speedcheck.providers.datacenter import SITES, DatacenterProvider, Site, select_sites

FILE_SIZE = 104_857_600
NEAR = Site("test-near", "Test", "Near City", "US", "north-america", "https://near.example/f.bin")
FAR = Site("test-far", "Test", "Far City", "DE", "europe", "https://far.example/f.bin")
DEAD = Site("test-dead", "Test", "Dead", "FR", "europe", "https://dead.example/f.bin")


def servers(*, delays=None, status=None, size=FILE_SIZE, honour_range=True):
    """Fake file servers. ``delays[host]`` is the delay before each response."""
    delays = delays if delays is not None else {"near.example": 0.002, "far.example": 0.05}
    log: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "dead.example":
            raise httpx.ConnectError("refused")
        await asyncio.sleep(delays.get(host, 0))
        code = (status or {}).get(host, 200)
        if code >= 400:
            return httpx.Response(code)
        if request.headers.get("range") == "bytes=0-0" and honour_range:
            log.append((host, "ping"))
            return httpx.Response(
                206, content=b"\0", headers={"Content-Range": f"bytes 0-0/{size}"}
            )
        log.append((host, "download"))

        async def body():
            for _ in range(8):
                await asyncio.sleep(0.002)
                yield b"\0" * 16384

        return httpx.Response(200, content=body(), headers={"Content-Length": str(size)})

    return httpx.MockTransport(handler), log


def provider(transport, sites=(NEAR, FAR, DEAD), **kw):
    return DatacenterProvider(
        transport=transport,
        sites=sites,
        test_seconds=kw.pop("test_seconds", 0.4),
        grace_s=0.05,
        stream_delay_s=0.01,
    )


def run(coro):
    return asyncio.run(coro)


# --- catalogue and --server matching ------------------------------------------------


def test_catalogue_is_well_formed():
    keys = [s.key for s in SITES]
    assert len(keys) == len(set(keys))
    assert all(s.url.startswith("https://") for s in SITES)
    assert {s.region for s in SITES} >= {"north-america", "europe", "asia"}


def test_select_sites_by_word():
    assert select_sites(None) == list(SITES)
    europe = select_sites("europe")
    assert europe and all(s.region == "europe" for s in europe)
    assert [s.key for s in select_sites("vultr-frankfurt")] == ["vultr-frankfurt"]
    assert [s.city for s in select_sites("DE")] == ["Frankfurt"]
    assert {s.key for s in select_sites("tokyo,singapore")} == {"vultr-tokyo", "vultr-singapore"}
    assert select_sites("new-jersey") == select_sites("New Jersey")
    us = select_sites("us")
    assert us and all(s.country == "US" for s in us)
    assert {s.company for s in select_sites("ovh")} == {"OVH"}


def test_select_sites_url_and_unknown():
    [custom] = select_sites("https://files.example/big.bin")
    assert custom.url == "https://files.example/big.bin" and custom.key == "files.example"
    with pytest.raises(ProviderUnavailable, match="no datacenter site matches 'atlantis'"):
        select_sites("atlantis")


# --- runs ---------------------------------------------------------------------------


def test_picks_the_nearest_site_and_measures():
    transport, log = servers()
    result = run(provider(transport).run(RunOptions()))
    assert result.ok
    assert result.server.colo == "test-near" and result.server.country == "US"
    assert result.download_mbps and result.download_mbps > 0
    assert result.upload_mbps is None  # download only
    assert result.latency_idle_ms is not None and result.latency_idle_ms < 50
    assert len(result.raw["pings_ms"]) == 10
    assert result.raw["candidates"] == 3 and result.raw["region"] == "north-america"
    assert result.bytes_received > 0 and result.bytes_sent == 0
    downloads = [h for h, kind in log if kind == "download"]
    assert set(downloads) == {"near.example"}


def test_server_option_restricts_to_one_site():
    transport, log = servers()
    p = DatacenterProvider(transport=transport, test_seconds=0.3, grace_s=0.05, stream_delay_s=0)
    result = run(p.run(RunOptions(server="https://far.example/f.bin")))
    assert result.ok and result.server.host == "far.example"
    assert {h for h, _ in log} == {"far.example"}


def test_no_download_measures_latency_only():
    transport, log = servers()
    result = run(provider(transport).run(RunOptions(download=False)))
    assert result.download_mbps is None and result.latency_idle_ms is not None
    assert not [k for _, k in log if k == "download"]


def test_data_cap_stops_the_download():
    transport, _ = servers()
    result = run(provider(transport, test_seconds=5).run(RunOptions(max_data_mb=0.2)))
    assert result.raw["data_cap_reached"] is True
    assert result.duration_s < 4


def test_small_file_is_rejected():
    transport, _ = servers(size=5_000)
    with pytest.raises(ProviderUnavailable, match="needs a test file"):
        run(provider(transport, sites=(NEAR,)).run(RunOptions()))


def test_rate_limit_is_reported_as_blocked():
    transport, _ = servers(status={"near.example": 429})
    with pytest.raises(ProviderBlocked, match="429"):
        run(provider(transport, sites=(NEAR,)).run(RunOptions()))


def test_every_site_dead():
    transport, _ = servers()
    with pytest.raises((NoConnectivity, ProviderUnavailable)):
        run(provider(transport, sites=(DEAD,)).run(RunOptions()))
    transport, _ = servers()
    with pytest.raises(NoConnectivity):
        run(provider(transport, sites=(DEAD, DEAD)).run(RunOptions()))


def test_server_ignoring_range_is_not_downloaded_in_full():
    transport, _ = servers(honour_range=False)
    result = run(provider(transport, sites=(NEAR,), test_seconds=0.2).run(RunOptions()))
    assert result.ok and result.latency_idle_ms is not None


def test_cli_accepts_server_for_datacenter_but_all_server_skips_it(monkeypatch):
    from speedcheck import cli

    seen = []

    async def fake_run_many(names, opts, progress, registry):
        seen.append((list(names), opts.server))
        return []

    monkeypatch.setattr(cli, "run_many", fake_run_many)
    with pytest.raises(SystemExit):
        cli.main(["run", "datacenter", "--server", "europe", "--json", "-q"])
    assert seen[0] == (["datacenter"], "europe")
    with pytest.raises(SystemExit):
        cli.main(["run", "--all", "--server", "nq.example", "--json", "-q"])
    assert "datacenter" not in seen[1][0]
    with pytest.raises(SystemExit):
        cli.main(["run", "--all", "--json", "-q"])
    assert "datacenter" in seen[2][0]
