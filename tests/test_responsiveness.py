"""RPM provider: maths, config handling and a full run against a fake server."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from speedcheck.errors import ProviderBlocked, ProviderSetupRequired, ProviderUnavailable
from speedcheck.providers import responsiveness as rpm
from speedcheck.providers.base import RunOptions

CONFIG = {
    "version": 1,
    "urls": {
        "small_download_url": "https://nq.example/small",
        "large_download_url": "https://nq.example/large",
        "upload_url": "https://nq.example/slurp",
    },
}


@pytest.mark.parametrize(
    ("value", "cls"),
    [
        (120, "poor"),
        (300, "poor"),
        (301, "fair"),
        (1000, "fair"),
        (4000, "good"),
        (6000, "good"),
        (6001, "excellent"),
    ],
)
def test_classify(value, cls):
    assert rpm.classify(value) == cls


@pytest.mark.parametrize(
    ("server", "url"),
    [
        ("nq.example", "https://nq.example/.well-known/nq"),
        ("https://nq.example/", "https://nq.example/.well-known/nq"),
        ("https://mensura.example/api/v1/gm/config", "https://mensura.example/api/v1/gm/config"),
    ],
)
def test_config_url(server, url):
    assert rpm.config_url(server) == url


def test_parse_config_strict_and_draft_example():
    assert rpm.parse_config(json.dumps(CONFIG))["upload_url"].endswith("/slurp")
    # The draft's own example omits the comma after "urls": {...}
    draft = (
        '{\n  "version": 1,\n  "urls": {\n    "large_download_url": "https://a/l",\n'
        '    "small_download_url": "https://a/s",\n    "upload_url": "https://a/u"\n  }\n'
        '  "test_endpoint": "edge.example"\n}'
    )
    assert rpm.parse_config(draft)["small_download_url"] == "https://a/s"
    with pytest.raises(ProviderUnavailable, match="version"):
        rpm.parse_config(json.dumps({**CONFIG, "version": 2}))
    with pytest.raises(ProviderUnavailable, match="missing"):
        rpm.parse_config(json.dumps({"version": 1, "urls": {}}))
    with pytest.raises(ProviderUnavailable, match="JSON"):
        rpm.parse_config("nope")


def test_is_stable():
    assert not rpm.is_stable([100, 100, 100])  # fewer than MAD values
    assert rpm.is_stable([100, 101, 99, 100])
    assert not rpm.is_stable([50, 80, 120, 200])
    assert not rpm.is_stable([0, 0, 0, 0])


def test_rpm_formula():
    # tcp 20, tls 20, http_f 20 -> foreign 3000; http_l 60 -> loaded 1000; overall 2000
    r = rpm.rpm_from([20.0] * 10, [20.0] * 10, [20.0] * 10, [60.0] * 10)
    assert r["foreign"] == pytest.approx(3000)
    assert r["loaded"] == pytest.approx(1000)
    assert r["rpm"] == pytest.approx(2000)
    # TCP-only (no TLS samples) and no self probes
    r = rpm.rpm_from([30.0], [], [30.0], [])
    assert (
        r["foreign"] == pytest.approx(2000)
        and r["loaded"] is None
        and r["rpm"] == pytest.approx(2000)
    )
    # trimmed mean drops the worst 5%: one 1000 ms outlier among 20 samples is ignored
    r = rpm.rpm_from([], [], [], [10.0] * 19 + [1000.0])
    assert r["loaded"] == pytest.approx(6000)
    assert rpm.rpm_from([], [], [], [])["rpm"] is None


def fake_server(*, config_status=200, small_delay=0.002, large_status=200):
    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in ("/.well-known/nq", "/config"):
            return httpx.Response(config_status, json=CONFIG)
        if path == "/small":
            await asyncio.sleep(small_delay)
            return httpx.Response(200, content=b"x")
        if path == "/large":

            async def body():
                for _ in range(100_000):
                    await asyncio.sleep(0.001)
                    yield b"\0" * 16384

            return httpx.Response(large_status, content=body())
        if path == "/slurp":
            await request.aread()
            return httpx.Response(200)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def provider(transport, **kw):
    return rpm.ResponsivenessProvider(
        transport=transport,
        interval_s=kw.pop("interval_s", 0.05),
        deadline_s=kw.pop("deadline_s", 3.0),
        probe_pairs_per_s=kw.pop("probe_pairs_per_s", 40),
    )


def run(coro):
    return asyncio.run(coro)


def test_full_run_against_fake_server():
    events = []
    result = run(provider(fake_server()).run(RunOptions(server="nq.example"), events.append))
    assert result.rpm and result.rpm > 0
    assert result.responsiveness_class in {"poor", "fair", "good", "excellent"}
    assert result.status in {"ok", "partial"}
    assert result.bytes_received > 0 and result.bytes_sent > 0
    assert result.raw["probes"] > 0 and result.raw["load_connections"] >= 2
    assert result.raw["parameters"]["mad"] == 4
    assert result.server.host == "nq.example"
    assert events[0].phase == "setup" and events[-1].phase == "done"


def test_slow_probes_give_a_lower_rpm():
    fast = run(provider(fake_server(small_delay=0.002)).run(RunOptions(server="nq.example")))
    slow = run(provider(fake_server(small_delay=0.05)).run(RunOptions(server="nq.example")))
    assert slow.rpm < fast.rpm


def test_needs_server_and_config_errors():
    with pytest.raises(ProviderSetupRequired, match="--server"):
        run(provider(fake_server()).run(RunOptions()))
    with pytest.raises(ProviderBlocked):
        run(provider(fake_server(config_status=403)).run(RunOptions(server="nq.example")))
    with pytest.raises(ProviderUnavailable):
        run(provider(fake_server(config_status=500)).run(RunOptions(server="nq.example")))


def test_failed_load_connection_aborts():
    with pytest.raises(ProviderUnavailable):
        run(
            provider(fake_server(large_status=500), deadline_s=1.0).run(
                RunOptions(server="https://nq.example/config")
            )
        )


def test_all_skips_server_only_providers(monkeypatch):
    from speedcheck import cli

    seen = []

    async def fake_run_many(names, opts, progress, registry):
        seen.append(list(names))
        return []

    monkeypatch.setattr(cli, "run_many", fake_run_many)
    with pytest.raises(SystemExit):
        cli.main(["run", "--all", "--json", "-q"])
    assert "rpm" not in seen[0] and "cloudflare" in seen[0]
    with pytest.raises(SystemExit):
        cli.main(["run", "--all", "--server", "nq.example", "--json", "-q"])
    assert set(seen[1]) <= {"rpm", "librespeed"} and "rpm" in seen[1]
