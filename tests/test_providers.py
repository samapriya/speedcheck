"""Provider contract tests against fake servers on localhost (no internet)."""

from __future__ import annotations

import asyncio
import json
import types

import httpx
import pytest
from websockets.asyncio.server import serve

from speedcheck.errors import (
    NoConnectivity,
    ProviderBlocked,
    ProviderSetupRequired,
    ProviderTimeout,
    ProviderUnavailable,
)
from speedcheck.providers import legacy
from speedcheck.providers.base import RunOptions
from speedcheck.providers.cloudflare import (
    DEFAULT_SEQUENCE,
    CloudflareProvider,
    Step,
    parse_server_time,
    parse_trace,
)
from speedcheck.providers.mlab_ndt7 import (
    DOWNLOAD_KEY,
    SUBPROTOCOL,
    UPLOAD_KEY,
    DirectionResult,
    MLabNdt7Provider,
    next_message_size,
    summarize_download,
    summarize_upload,
)

# ================================ Cloudflare ======================================

MULTI_ENTRY = (
    "cfSpeedEdge;dur=4, cfSpeedWorker;dur=21, "
    'cfL4;desc="?proto=TCP&rtt=21885&min_rtt=20002&lost=0&retrans=0"'
)


@pytest.mark.parametrize(
    ("header", "expected_s"),
    [
        (MULTI_ENTRY, 0.025),
        ("cfSpeedWorker;dur=1955, cfSpeedEdge;dur=4", 1.959),
        ("cfRequestDuration;dur=12.5", 0.0125),
        ('cfL4;desc="?rtt=1"', 0.0),
        ("", 0.0),
        (None, 0.0),
    ],
)
def test_parse_server_time(header, expected_s):
    assert parse_server_time(header) == pytest.approx(expected_s)


def test_parse_trace():
    trace = parse_trace("fl=1\nip=192.0.2.1\ncolo=DFW\nloc=US\nbad line\n")
    assert trace == {"fl": "1", "ip": "192.0.2.1", "colo": "DFW", "loc": "US"}


def test_default_sequence_matches_engine():
    assert len(DEFAULT_SEQUENCE) == 14
    assert DEFAULT_SEQUENCE[1] == Step("download", 100_000, 1, bypass_min_duration=True)
    assert DEFAULT_SEQUENCE[-1] == Step("download", 250_000_000, 2)


def cloudflare_app(
    *, status=200, server_ms=None, delay=None, trace="ip=192.0.2.1\ncolo=DFW\nloc=US\n"
):
    """A fake speed.cloudflare.com. ``server_ms(kind, size)`` sets Server-Timing."""
    calls: list[tuple[str, int]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/cdn-cgi/trace":
            return httpx.Response(200, text=trace)
        if path == "/__down":
            size = int(request.url.params["bytes"])
            kind = "latency" if size == 0 else "download"
        elif path == "/__up":
            size = len(request.content)
            kind = "upload"
        else:
            return httpx.Response(404)
        calls.append((kind, size))
        if delay:
            await asyncio.sleep(delay(kind, size))
        headers = {}
        if server_ms:
            headers["server-timing"] = (
                f"cfSpeedEdge;dur=1, cfSpeedWorker;dur={server_ms(kind, size)}"
            )
        body = b"\0" * size if kind == "download" else b""
        return httpx.Response(status, headers=headers, content=body)

    return httpx.MockTransport(handler), calls


SMALL = (
    Step("latency", 0, 5),
    Step("download", 100_000, 3),
    Step("upload", 100_000, 3),
    Step("download", 1_000_000, 2),
    Step("upload", 1_000_000, 2),
)


def run(coro):
    return asyncio.run(coro)


def test_cloudflare_result_shape_and_counts():
    # Every transfer takes >= 10 ms so all samples count toward the percentile;
    # with instant fakes the result depended on machine load (seen as a flaky failure).
    transport, calls = cloudflare_app(
        server_ms=lambda kind, size: 20 if kind == "upload" else 0,
        delay=lambda kind, size: 0.015 if kind in ("upload", "download") else 0,
    )
    provider = CloudflareProvider(transport=transport, sequence=SMALL)
    events = []
    result = run(provider.run(RunOptions(), events.append))
    assert result.ok
    assert result.client.ip == "192.0.2.1" and result.client.ip_version == 4
    assert result.server.colo == "DFW"
    assert result.raw["country"] == "US"
    assert result.bytes_received == 3 * 100_000 + 2 * 1_000_000
    assert result.bytes_sent == 3 * 100_000 + 2 * 1_000_000
    # upload speed = bits / server time: 1 MB in 21 ms -> ~381 Mbps; p90 favours the 1 MB set
    assert result.upload_mbps == pytest.approx(1_000_000 * 8 / 0.021 / 1e6, rel=0.01)
    assert result.latency_idle_ms is not None and result.jitter_ms is not None
    assert result.download_mbps > 0
    assert sum(1 for k, _ in calls if k == "latency") == 5
    assert events[-1].phase == "done"
    assert {e.phase for e in events} >= {"setup", "latency", "download", "upload"}


def test_cloudflare_respects_direction_flags():
    transport, calls = cloudflare_app()
    result = run(
        CloudflareProvider(transport=transport, sequence=SMALL).run(RunOptions(upload=False))
    )
    assert result.upload_mbps is None
    assert not [c for c in calls if c[0] == "upload"]


def test_cloudflare_finish_rule_skips_larger_sets():
    # every 100 kB download takes 1.1 s -> the 1 MB set is skipped
    transport, calls = cloudflare_app(
        delay=lambda kind, size: 1.1 if kind == "download" and size == 100_000 else 0
    )
    seq = (Step("download", 100_000, 1), Step("download", 1_000_000, 2))
    result = run(
        CloudflareProvider(transport=transport, sequence=seq).run(RunOptions(upload=False))
    )
    assert [c for c in calls if c[0] != "latency"] == [("download", 100_000)]
    # The 1.1 s transfer is long enough to count loaded-latency probes (every 400 ms).
    assert result.raw["loaded_samples"]["download"] >= 2
    assert result.latency_loaded_down_ms is not None
    assert result.latency_loaded_up_ms is None


def test_cloudflare_drops_requests_under_10ms_from_percentile():
    # 100 kB requests are instant (excluded), 1 MB requests take 50 ms
    transport, _ = cloudflare_app(delay=lambda kind, size: 0.05 if size == 1_000_000 else 0)
    seq = (Step("download", 100_000, 5), Step("download", 1_000_000, 3))
    result = run(
        CloudflareProvider(transport=transport, sequence=seq).run(RunOptions(upload=False))
    )
    assert result.download_mbps < 200  # ~160 Mbps, not the instant small requests


@pytest.mark.parametrize(
    ("status", "error"),
    [(403, ProviderBlocked), (429, ProviderBlocked), (503, ProviderUnavailable)],
)
def test_cloudflare_http_errors(status, error):
    transport, _ = cloudflare_app(status=status)
    with pytest.raises(error):
        run(CloudflareProvider(transport=transport, sequence=SMALL).run(RunOptions()))


def test_cloudflare_size_cap_ends_ramp_instead_of_failing():
    calls = []

    def handler(request):
        if request.url.path == "/cdn-cgi/trace":
            return httpx.Response(200, text="ip=2001:db8::1\n")
        size = int(request.url.params["bytes"])
        calls.append(size)
        if size > 50_000_000:
            return httpx.Response(403, content=b"0")
        return httpx.Response(200, content=b"\0" * size)

    seq = (
        Step("download", 100_000, 2),
        Step("download", 100_000_000, 3),
        Step("download", 1_000, 1),
    )
    result = run(
        CloudflareProvider(transport=httpx.MockTransport(handler), sequence=seq).run(
            RunOptions(upload=False)
        )
    )
    assert result.ok and result.download_mbps
    assert result.raw["size_refused"] == {"download": 100_000_000}
    assert calls == [100_000, 100_000, 100_000_000]  # stopped after the first refusal
    assert result.client.ip_version == 6


def test_cloudflare_stall_after_good_samples_keeps_result():
    def handler(request):
        if request.url.path == "/cdn-cgi/trace":
            return httpx.Response(200, text="ip=192.0.2.1\n")
        size = int(request.url.params["bytes"])
        if size >= 10_000_000:
            raise httpx.ReadTimeout("stalled")
        return httpx.Response(200, content=b"\0" * size)

    seq = (Step("download", 100_000, 3), Step("download", 10_000_000, 2))
    result = run(
        CloudflareProvider(transport=httpx.MockTransport(handler), sequence=seq).run(
            RunOptions(upload=False)
        )
    )
    assert result.ok and result.download_mbps
    assert result.raw["size_timed_out"] == {"download": 10_000_000}


def test_cloudflare_slow_estimate_step_does_not_end_the_ramp():
    # The single-request estimate stalls for 1.2 s; the real sets must still run.
    first = {"done": False}

    def delay(kind, size):
        if kind == "download" and not first["done"]:
            first["done"] = True
            return 1.2
        return 0.02 if kind == "download" else 0  # realistic: above the 10 ms floor

    transport, calls = cloudflare_app(delay=delay)
    seq = (
        Step("download", 100_000, 1, bypass_min_duration=True),
        Step("download", 100_000, 2),
        Step("download", 1_000_000, 2),
    )
    result = run(
        CloudflareProvider(transport=transport, sequence=seq).run(RunOptions(upload=False))
    )
    assert [c for c in calls if c[0] == "download"].count(("download", 1_000_000)) == 2
    assert result.download_mbps > 100  # not dragged down to the stalled estimate


def test_cloudflare_soft_deadline_reports_partial_ramp():
    transport, calls = cloudflare_app(delay=lambda kind, size: 0.3 if kind == "download" else 0)
    seq = tuple(Step("download", 100_000, 2) for _ in range(10))
    result = run(
        CloudflareProvider(transport=transport, sequence=seq).run(
            RunOptions(upload=False, timeout_s=1.0)
        )
    )
    assert result.ok and result.download_mbps
    assert result.raw["stopped_early_for_time"] is True
    assert len([c for c in calls if c[0] == "download"]) < 20


def test_cloudflare_403_before_any_success_is_blocked():
    def handler(request):
        if request.url.path == "/cdn-cgi/trace":
            return httpx.Response(200, text="ip=192.0.2.1\n")
        return httpx.Response(403)

    with pytest.raises(ProviderBlocked):
        run(
            CloudflareProvider(transport=httpx.MockTransport(handler), sequence=SMALL).run(
                RunOptions()
            )
        )


def test_cloudflare_network_errors():
    def failing(exc):
        def handler(request):
            raise exc

        return httpx.MockTransport(handler)

    with pytest.raises(NoConnectivity):
        run(CloudflareProvider(transport=failing(httpx.ConnectError("down"))).run(RunOptions()))
    with pytest.raises(ProviderTimeout):
        run(CloudflareProvider(transport=failing(httpx.ReadTimeout("slow"))).run(RunOptions()))
    with pytest.raises(ProviderUnavailable):
        run(
            CloudflareProvider(transport=failing(httpx.RemoteProtocolError("bad"))).run(
                RunOptions()
            )
        )


# ================================== M-Lab ==========================================


def test_next_message_size_follows_spec():
    assert next_message_size(8192, 8192) == 8192  # not yet 16x
    assert next_message_size(8192, 16 * 8192 + 1) == 16384
    assert next_message_size(1 << 24, 10**12) == 1 << 24


def test_summaries():
    d = DirectionResult(
        num_bytes=12_500_000,
        elapsed_s=1.0,
        measurements=[
            {"TCPInfo": {"MinRTT": 21000, "BytesSent": 1000, "BytesRetrans": 0}},
            {"TCPInfo": {"MinRTT": 19000, "BytesSent": 2000, "BytesRetrans": 20}},
            {"Origin": "client"},
        ],
    )
    s = summarize_download(d)
    assert s["download_mbps"] == pytest.approx(100.0)
    assert s["min_rtt_ms"] == 19.0
    assert s["retransmit_pct"] == pytest.approx(1.0)
    up = DirectionResult(
        num_bytes=999,
        elapsed_s=1.0,
        measurements=[{"AppInfo": {"NumBytes": 5_000_000, "ElapsedTime": 2_000_000}}],
    )
    assert summarize_upload(up) == pytest.approx(20.0)
    assert summarize_upload(DirectionResult(num_bytes=125_000, elapsed_s=1.0)) == pytest.approx(1.0)
    assert summarize_download(DirectionResult())["min_rtt_ms"] is None


async def ndt7_server(handler_log):
    async def handler(ws):
        path = ws.request.path
        handler_log.append((path, ws.subprotocol))
        if path.startswith("/ndt/v7/download"):
            await ws.send(
                json.dumps({"TCPInfo": {"MinRTT": 15000, "BytesSent": 100, "BytesRetrans": 1}})
            )
            for _ in range(20):
                await ws.send(b"\0" * 65536)
            await ws.send(
                json.dumps(
                    {"TCPInfo": {"MinRTT": 12000, "BytesSent": 1_310_720, "BytesRetrans": 131}}
                )
            )
            await ws.close()
        else:
            received = 0
            async for message in ws:
                received += len(message)
            # close by client; nothing else to do
            handler_log.append(("received", received))

    return await serve(handler, "127.0.0.1", 0, subprotocols=[SUBPROTOCOL], max_size=1 << 24)


def locate_transport(urls_list, status=200):
    def handler(request):
        return httpx.Response(
            status,
            json={
                "results": [
                    {
                        "machine": f"mlab{i}",
                        "location": {"city": "Testville", "country": "US"},
                        "urls": urls,
                    }
                    for i, urls in enumerate(urls_list)
                ]
            },
        )

    return httpx.MockTransport(handler)


def test_mlab_against_local_ndt7_server():
    async def scenario():
        log: list = []
        server = await ndt7_server(log)
        port = server.sockets[0].getsockname()[1]
        base = f"ws://127.0.0.1:{port}"
        dead = "ws://127.0.0.1:9"  # nothing listens: first server fails, second is used
        provider = MLabNdt7Provider(
            transport=locate_transport(
                [
                    {DOWNLOAD_KEY: f"{dead}/ndt/v7/download", UPLOAD_KEY: f"{dead}/ndt/v7/upload"},
                    {
                        DOWNLOAD_KEY: f"{base}/ndt/v7/download?access_token=t",
                        UPLOAD_KEY: f"{base}/ndt/v7/upload?access_token=t",
                    },
                ]
            ),
            test_seconds=0.5,
        )
        events = []
        try:
            result = await provider.run(RunOptions(), events.append)
        finally:
            server.close()
            await server.wait_closed()
        return result, log, events

    result, log, events = asyncio.run(scenario())
    assert result.ok
    assert result.server.name == "mlab1" and result.server.city == "Testville"
    assert result.bytes_received == 20 * 65536
    assert result.latency_idle_ms == 12.0  # min of MinRTT values
    assert result.tcp_retransmit_pct == pytest.approx(0.01, rel=0.01)
    assert result.upload_mbps > 0 and result.bytes_sent > 0
    assert ("/ndt/v7/download?access_token=t", "net.measurementlab.ndt.v7") in log
    assert any(entry[0] == "received" and entry[1] > 0 for entry in log)
    assert events[-1].phase == "done"


def test_mlab_locate_failures():
    with pytest.raises(ProviderUnavailable):
        run(MLabNdt7Provider(transport=locate_transport([], status=200)).run(RunOptions()))
    with pytest.raises(ProviderUnavailable):
        run(MLabNdt7Provider(transport=locate_transport([], status=500)).run(RunOptions()))

    def down(request):
        raise httpx.ConnectError("offline")

    with pytest.raises(NoConnectivity):
        run(MLabNdt7Provider(transport=httpx.MockTransport(down)).run(RunOptions()))


def test_mlab_all_servers_fail():
    dead = "ws://127.0.0.1:9"
    provider = MLabNdt7Provider(
        transport=locate_transport([{DOWNLOAD_KEY: f"{dead}/d", UPLOAD_KEY: f"{dead}/u"}] * 2)
    )
    with pytest.raises(ProviderUnavailable, match="every located"):
        run(provider.run(RunOptions()))


# ================================= legacy ==========================================


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("370", "Mbps", 370.0),
        ("1.2", "Gbps", 1200.0),
        ("900", "Kbps", 0.9),
        ("x", "Mbps", None),
        (float("nan"), "Mbps", None),
        ("5", "furlongs", None),
    ],
)
def test_to_mbps(value, unit, expected):
    assert legacy.to_mbps(value, unit) == (pytest.approx(expected) if expected else None)


def test_fast_conversion():
    raw = types.SimpleNamespace(
        download_speed=370,
        download_unit="Mbps",
        upload_speed=39,
        upload_unit="Mbps",
        latency=25,
        buffer_bloat=60,
        user_location="X",
    )
    r = legacy.FastProvider().convert(raw)
    assert (r.download_mbps, r.upload_mbps, r.latency_idle_ms, r.latency_loaded_down_ms) == (
        370,
        39,
        25,
        60,
    )


def test_speedsmart_conversion():
    r = legacy.SpeedSmartProvider().convert(
        {
            "download_speed": 515.2,
            "upload_speed": 42.17,
            "ping_speed": 32,
            "jitter": 21.24,
            "server_name": "Dallas, TX",
        }
    )
    assert r.download_mbps == 515.2 and r.jitter_ms == 21.24 and r.server.name == "Dallas, TX"
    with pytest.raises(ProviderUnavailable):
        legacy.SpeedSmartProvider().convert({})


def test_openspeedtest_is_known_broken():
    p = legacy.OpenSpeedTestProvider()
    assert p.available().status == "broken"
    with pytest.raises(ProviderUnavailable):
        run(p.run(RunOptions()))


def test_legacy_adapter_redirects_stdout_and_maps_errors(monkeypatch, capsys):
    import sys

    p = legacy.SpeedSmartProvider()

    def fake():
        print("progress noise")
        return {"download_speed": 1.0}

    # A stand-in module, so the test does not need Playwright installed.
    fake_module = types.SimpleNamespace(speedsmart_speed_test=fake)
    monkeypatch.setitem(sys.modules, "speedcheck.speedtest_speedsmart", fake_module)
    result = run(p.run(RunOptions()))
    captured = capsys.readouterr()
    assert result.download_mbps == 1.0
    assert "progress noise" not in captured.out and "progress noise" in captured.err

    for exc, expected in [
        (TimeoutError("slow"), ProviderTimeout),
        (RuntimeError("Executable doesn't exist at /x"), ProviderSetupRequired),
        (RuntimeError("boom"), ProviderUnavailable),
    ]:

        def raiser(exc=exc):
            raise exc

        monkeypatch.setattr(fake_module, "speedsmart_speed_test", raiser)
        with pytest.raises(expected):
            run(p.run(RunOptions()))

    monkeypatch.setattr(fake_module, "speedsmart_speed_test", lambda: None)
    with pytest.raises(ProviderUnavailable):
        run(p.run(RunOptions()))


def test_legacy_available_reports_missing_dependency(monkeypatch):
    p = legacy.FastProvider()
    monkeypatch.setattr(p, "module", "speedcheck_does_not_exist")
    assert p.available().status == "setup_required"
