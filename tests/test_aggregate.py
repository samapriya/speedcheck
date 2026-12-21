"""--repeat medians, line capacity, `speedcheck explain`, and SpeedResult.from_dict."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from speedcheck import cli, output
from speedcheck.aggregate import capacity, combine, combine_all
from speedcheck.models import ClientInfo, ConnectionInfo, ErrorInfo, Method, ServerInfo, SpeedResult

M = Method(name="fake/1", transport="https", aggregation="fake")
T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def r(provider="cloudflare", minutes=0, **kw):
    return SpeedResult(provider=provider, method=M, timestamp=T0 + timedelta(minutes=minutes), **kw)


def test_combine_takes_medians_and_keeps_the_range():
    runs = [
        r(download_mbps=470, upload_mbps=50, latency_idle_ms=25, bytes_received=10, duration_s=10),
        r(
            minutes=2,
            download_mbps=210,
            upload_mbps=52,
            latency_idle_ms=40,
            bytes_received=10,
            duration_s=11,
        ),
        r(
            minutes=4,
            download_mbps=495,
            upload_mbps=56,
            latency_idle_ms=26,
            rpm=500,
            bytes_received=10,
            duration_s=9,
        ),
    ]
    c = combine(runs)
    assert c.download_mbps == 470 and c.upload_mbps == 52 and c.latency_idle_ms == 26
    assert c.rpm == 500
    assert c.bytes_received == 30 and c.duration_s == 30
    assert c.timestamp == T0 and c.status == "ok"
    assert c.raw["repeat"] == {
        "runs": 3,
        "succeeded": 3,
        "download_mbps": [470, 210, 495],
        "upload_mbps": [50, 52, 56],
        "latency_idle_ms": [25, 40, 26],
    }
    assert combine(runs[:1]) is runs[0]
    with pytest.raises(ValueError):
        combine([])


def test_combine_with_failures():
    failed = SpeedResult.failed("cloudflare", M, "timeout", "slow")
    mixed = combine([r(download_mbps=400), failed])
    assert (
        mixed.status == "partial" and mixed.error.code == "timeout" and mixed.download_mbps == 400
    )
    all_failed = combine([failed, failed])
    assert all_failed.status == "error" and all_failed.raw["repeat"]["succeeded"] == 0


def test_combine_all_keeps_provider_order():
    out = combine_all(
        [r("a", download_mbps=1), r("b", download_mbps=2), r("a", minutes=1, download_mbps=3)]
    )
    assert [x.provider for x in out] == ["a", "b"] and out[0].download_mbps == 2


def test_capacity_is_the_best_provider_median():
    # Today's shape: a far LibreSpeed server reads low; the line carries ~483.
    results = [
        r("cloudflare", download_mbps=480.6, upload_mbps=55.8),
        r("mlab", download_mbps=483.4, upload_mbps=53.6),
        r("librespeed", download_mbps=272.8, upload_mbps=33.7),
        SpeedResult.failed("fast", M, "timeout", "x"),
    ]
    assert capacity(results) == {
        "download_mbps": 483.4,
        "download_from": "mlab",
        "upload_mbps": 55.8,
        "upload_from": "cloudflare",
    }
    assert capacity([]) == {}
    text = output.table(results)
    assert "capacity" in text and "best median (mlab)" in text
    assert json.loads(output.to_json(results))["summary"]["capacity"]["download_mbps"] == 483.4


def test_repeat_line():
    c = combine(
        [r(download_mbps=470, upload_mbps=50), r(minutes=1, download_mbps=495, upload_mbps=56)]
    )
    assert (
        output.repeat_line([c])
        == "Repeated 2x (medians shown; range): cloudflare down 470-495, up 50-56"
    )
    assert output.repeat_line([r(download_mbps=1)]) is None


def test_from_dict_round_trip_including_connection():
    full = r(
        download_mbps=1.0,
        server=ServerInfo(name="s"),
        client=ClientInfo(ip_version=4),
        connection=ConnectionInfo(kind="wifi", link_rate_mbps=866.7),
        error=ErrorInfo("invalid", "x"),
        status="partial",
    )
    back = SpeedResult.from_dict(json.loads(full.to_json()))
    assert back == full and back.connection.kind == "wifi"


@pytest.fixture
def fake_runs(monkeypatch):
    calls = []

    def install(make):
        async def fake_run_many(names, opts, progress, registry):
            calls.append(list(names))
            return [make(n, i) for i, n in enumerate(names)]

        monkeypatch.setattr(cli, "run_many", fake_run_many)

    install.calls = calls
    return install


def test_run_repeat_round_robin_and_history_keeps_every_run(fake_runs, capsys):
    fake_runs(lambda name, i: r(name, download_mbps=100.0 + i))
    with pytest.raises(SystemExit) as exc:
        cli.main(["run", "cloudflare", "mlab", "--repeat", "3", "-q", "--json"])
    assert exc.value.code == 0
    assert fake_runs.calls[0] == ["cloudflare", "mlab"] * 3
    data = json.loads(capsys.readouterr().out)
    by = {x["provider"]: x for x in data["results"]}
    assert by["cloudflare"]["download_mbps"] == 102.0  # median of 100, 102, 104
    assert by["cloudflare"]["raw"]["repeat"]["runs"] == 3

    with pytest.raises(SystemExit):
        cli.main(["history", "--json", "--last", "100"])
    assert len(json.loads(capsys.readouterr().out)) == 6  # every individual run saved


def test_explain_rereads_the_latest_run(fake_runs, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["explain"])
    assert exc.value.code == 0 and "No saved runs yet" in capsys.readouterr().out

    wifi = ConnectionInfo(kind="wifi", link_rate_mbps=866.7)
    fake_runs(
        lambda name, i: r(
            name, download_mbps=490.0, latency_idle_ms=25, latency_loaded_up_ms=200, connection=wifi
        )
    )
    with pytest.raises(SystemExit):
        cli.main(["run", "cloudflare", "-q", "--json"])
    fake_runs(lambda name, i: r(name, download_mbps=50.0))
    with pytest.raises(SystemExit):
        cli.main(["run", "mlab", "-q", "--json"])
    capsys.readouterr()

    with pytest.raises(SystemExit):
        cli.main(["explain", "--run", "2"])
    out = capsys.readouterr().out
    assert "Run from" in out and "cloudflare" in out
    assert "Problem: Bufferbloat while uploading" in out
    assert "Wi-Fi is likely the bottleneck" in out

    with pytest.raises(SystemExit):
        cli.main(["explain", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["results"][0]["provider"] == "mlab" and "diagnosis" in data

    with pytest.raises(SystemExit) as exc:
        cli.main(["explain", "--run", "9"])
    assert exc.value.code == 2
