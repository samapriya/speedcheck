"""Monitor loop with a fake clock: probes, full tests, alerts and cooldowns."""

from __future__ import annotations

import asyncio
import itertools
import random

import httpx
import pytest

from speedcheck import cli
from speedcheck.history import History
from speedcheck.models import Method, SpeedResult
from speedcheck.monitor import Monitor, MonitorConfig, make_webhook, parse_duration
from speedcheck.thresholds import Thresholds

M = Method(name="fake/1", transport="https", aggregation="fake")


class FakeClock:
    def __init__(self):
        self.now = 0.0

    @property
    def elapsed(self):
        return self.now


def build(
    tmp_path,
    *,
    internet,
    gateway=None,
    results=None,
    every=600,
    probe_every=60,
    cycles=3,
    thresholds=None,
):
    clock = FakeClock()
    internet_values = iter(internet)
    seen_runs = []
    notified = []
    probe_calls: list[float] = []
    out = []

    async def run_many(names, opts):
        seen_runs.append((list(names), clock.now))
        return results or [SpeedResult(provider="cloudflare", method=M, download_mbps=300.0)]

    async def probe_internet():
        probe_calls.append(clock.now)
        return next(internet_values, 20.0)

    async def probe_gateway():
        return gateway

    async def notify(payload):
        notified.append(payload)

    async def sleep(seconds):
        clock.now += seconds

    store = History(tmp_path / "h.sqlite3")
    monitor = Monitor(
        MonitorConfig(
            providers=["cloudflare"],
            every_s=every,
            probe_every_s=probe_every,
            thresholds=thresholds or Thresholds(),
            max_cycles=cycles,
        ),
        run_many=run_many,
        history=store,
        probe_internet=probe_internet,
        probe_gateway=probe_gateway,
        notify=notify,
        out=out.append,
        sleep=sleep,
        rng=random.Random(1),
    )
    monitor.clock = clock
    monitor.probe_calls = probe_calls
    return monitor, store, seen_runs, notified, out


def test_parse_duration():
    assert parse_duration("90") == 90 and parse_duration("90s") == 90
    assert (
        parse_duration("30m") == 1800
        and parse_duration("2h") == 7200
        and parse_duration("1d") == 86400
    )
    with pytest.raises(ValueError):
        parse_duration("soon")


def test_schedule_probes_and_history(tmp_path):
    monitor, store, runs, notified, out = build(tmp_path, internet=[], gateway=3.0)
    asyncio.run(monitor.run())
    # Three full tests, about 600 s apart (+-10% jitter), the first at t=0.
    times = [t for _, t in runs]
    assert times[0] == 0 and len(times) == 3
    for a, b in itertools.pairwise(times):
        assert 540 <= b - a <= 660
    probes = store.probes()
    assert {p[1] for p in probes} == {"internet", "gateway"}
    # About one probe a minute over the ~20 simulated minutes, 60 s apart.
    calls = monitor.probe_calls
    assert len(calls) >= 18
    assert all(b - a >= 60 for a, b in itertools.pairwise(calls))
    assert len(store.rows()) == 3
    assert "cloudflare" in out[0] and "300.0 Mbps" in out[0]
    assert notified == []


def test_outage_and_recovery_alerts(tmp_path):
    lost = [None] * 7 + [25.0]
    monitor, _, _, notified, _ = build(tmp_path, internet=lost, gateway=2.0, cycles=1, every=3600)
    # first full test happens at t=0; keep the loop running long enough for the probes
    monitor.config.max_cycles = 2
    asyncio.run(monitor.run())
    rules = [n["rule"] for n in notified]
    assert rules[:2] == ["outage", "recovered"]
    assert notified[0]["router_answers"] is True
    assert "speedcheck:" in notified[0]["text"]


def test_threshold_alert_cooldown(tmp_path):
    slow = [SpeedResult(provider="cloudflare", method=M, download_mbps=50.0)]
    monitor, _, _, notified, _ = build(
        tmp_path,
        internet=[],
        results=slow,
        every=300,
        cycles=4,
        thresholds=Thresholds(min_download_mbps=100),
    )
    asyncio.run(monitor.run())
    breaches = [n for n in notified if n["rule"] == "min_download_mbps"]
    # Four breaching tests ~5 min apart, but at most one alert per 15 minutes.
    assert 1 <= len(breaches) <= 2
    assert breaches[0]["value"] == 50.0 and breaches[0]["limit"] == 100


def test_all_failed_alert_and_broken_webhook(tmp_path, capsys):
    failed = [SpeedResult.failed("cloudflare", M, "timeout", "slow")]
    monitor, _, _, _, _ = build(tmp_path, internet=[], results=failed, cycles=1)

    async def broken(payload):
        raise httpx.ConnectError("webhook down")

    monitor.notify = broken
    asyncio.run(monitor.run())  # must not raise
    err = capsys.readouterr().err
    assert "ALERT all_failed" in err and "webhook failed" in err


def test_webhook_posts_json():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    original = httpx.AsyncClient

    class Patched(original):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **k)

    httpx.AsyncClient = Patched
    try:
        asyncio.run(make_webhook("https://hooks.example/x")({"rule": "outage"}))
    finally:
        httpx.AsyncClient = original
    assert seen[0].method == "POST" and b'"rule": "outage"' in seen[0].content.replace(
        b'":"', b'": "'
    )


def test_internet_probe_times_the_warm_request(monkeypatch):
    from speedcheck import monitor

    state = {"n": 0, "fail": False}

    async def handler(request):
        state["n"] += 1
        if state["fail"]:
            raise httpx.ConnectError("offline")
        if state["n"] % 2 == 1:
            await asyncio.sleep(0.08)  # the first request pays for set-up
        return httpx.Response(200, text="ip=192.0.2.1")

    original = httpx.AsyncClient

    class Patched(original):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **k)

    monkeypatch.setattr(httpx, "AsyncClient", Patched)

    async def scenario():
        probe, close = monitor.make_internet_probe()
        try:
            warm = await probe()
            state["fail"] = True
            lost = await probe()
        finally:
            await close()
        return warm, lost

    warm, lost = asyncio.run(scenario())
    assert warm is not None and warm < 60  # the fast second request, not the 80 ms first
    assert lost is None


def test_monitor_cli_validation(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["monitor", "--every", "soon"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        cli.main(["monitor", "--every", "10s"])
    assert exc.value.code == 2 and "at least 60s" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        cli.main(["monitor", "nope"])
    assert exc.value.code == 2


def test_monitor_cli_runs_count_cycles(monkeypatch, capsys):
    async def fake_run_many(names, opts, progress=None, registry=None):
        return [SpeedResult(provider=names[0], method=M, download_mbps=123.0)]

    async def no_probe():
        return 10.0

    async def nothing():
        return None

    monkeypatch.setattr(cli, "run_many", fake_run_many)
    monkeypatch.setattr("speedcheck.monitor.make_internet_probe", lambda: (no_probe, nothing))
    monkeypatch.setattr("speedcheck.monitor.gateway_probe", no_probe)
    with pytest.raises(SystemExit) as exc:
        cli.main(["monitor", "--count", "1", "--every", "60s"])
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert "123.0 Mbps" in captured.out and "monitoring cloudflare" in captured.err
