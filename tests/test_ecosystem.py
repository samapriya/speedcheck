"""'Good for' scores, Prometheus and Influx output, and the /metrics server."""

from __future__ import annotations

import json
import threading
import urllib.request
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer

import pytest

from speedcheck import cli, output, scores
from speedcheck.history import History
from speedcheck.models import ClientInfo, ErrorInfo, Method, ServerInfo, SpeedResult
from speedcheck.serve import latest_per_provider, make_handler, result_from_dict

M = Method(name="fake/1", transport="https", aggregation="fake")
TS = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def r(provider="cloudflare", **kw):
    return SpeedResult(provider=provider, method=M, timestamp=TS, **kw)


# --- scores ---------------------------------------------------------------------------


def test_interpolate_matches_qoo():
    # draft-ietf-ippm-qoo worked example: optimal 200 ms, unacceptable 500 ms, measured 350 -> 50
    assert scores.interpolate(350, 200, 500) == 50
    assert scores.interpolate(100, 200, 500) == 100
    assert scores.interpolate(900, 200, 500) == 0
    # loss: optimal 1%, unacceptable 5%, measured 2% -> 75
    assert scores.interpolate(2, 1, 5) == 75
    assert scores.interpolate(1, 1, 1) == 100 and scores.interpolate(2, 1, 1) == 0


def test_score_is_the_lowest_part_and_prefers_loaded_latency():
    profile = scores.Profile("video_calls", 4, 4, latency_ok_ms=60, latency_bad_ms=300)
    good = [r(download_mbps=400, upload_mbps=40, latency_idle_ms=20, latency_loaded_down_ms=60)]
    s = scores.score(good, profile)
    assert s.score == 100 and s.label == "great"
    bloated = [
        r(
            download_mbps=400,
            upload_mbps=40,
            latency_idle_ms=20,
            latency_loaded_up_ms=180,
            latency_loaded_p95_ms=900,
        )
    ]
    s = scores.score(bloated, profile)
    assert s.score == 50 and s.limiting == "latency (loaded latency)" and s.label == "okay"
    slow_up = [r(download_mbps=400, upload_mbps=1, latency_idle_ms=20)]
    s = scores.score(slow_up, profile)
    assert s.score == 0 and s.limiting == "upload" and s.label == "unusable"
    lossy = [r(download_mbps=400, upload_mbps=40, latency_idle_ms=20, packet_loss_pct=4.0)]
    assert scores.score(lossy, scores.Profile("x", 1, 1, 60, 300, 0, 5)).limiting == "packet loss"
    assert scores.score([], profile).score is None
    assert scores.score([r()], profile).label == "unknown"


def test_scores_file_round_trip(tmp_path):
    path = tmp_path / "scores.toml"
    path.write_text(scores.default_toml())
    loaded = scores.load_profiles(path)
    assert [p.name for p in loaded] == [p.name for p in scores.DEFAULT_PROFILES]
    path.write_text(
        "[office]\nmin_download_mbps = 50\nmin_upload_mbps = 10\nlatency_ok_ms = 40\nlatency_bad_ms = 200\n"
    )
    assert [p.name for p in scores.load_profiles(path)] == ["office"]
    assert scores.load_profiles(tmp_path / "missing.toml") == scores.DEFAULT_PROFILES


def test_scores_appear_in_table_and_json():
    results = [
        r(download_mbps=400, upload_mbps=40, latency_idle_ms=20),
        r("mlab", download_mbps=450, upload_mbps=45, latency_idle_ms=22),
    ]
    assert "Good for: video calls great" in output.table(results)
    data = json.loads(output.to_json(results))
    assert data["scores"]["gaming"]["label"] in {"great", "good"}


def test_scores_command(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["scores"])
    assert exc.value.code == 0 and "built-in defaults" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["scores", "--edit"])
    path = scores.config_path()
    assert path.exists() and "[video_calls]" in path.read_text()
    with pytest.raises(SystemExit):
        cli.main(["scores"])
    assert str(path) in capsys.readouterr().out


# --- exporters ------------------------------------------------------------------------


def test_prometheus_format():
    text = output.to_prometheus(
        [
            r(download_mbps=480.5, rpm=505),
            SpeedResult.failed('weird"name', M, "timeout", "slow", timestamp=TS),
        ]
    )
    assert "# TYPE speedcheck_download_mbps gauge" in text
    assert 'speedcheck_download_mbps{provider="cloudflare"} 480.5' in text
    assert 'speedcheck_rpm{provider="cloudflare"} 505' in text
    assert 'speedcheck_up{provider="weird\\"name"} 0' in text
    assert "speedcheck_upload_mbps" not in text  # nothing measured, no series
    assert f"{TS.timestamp():.3f}" in text


def test_influx_format():
    line = output.to_influx([r(provider="my lab", download_mbps=480.5, bytes_sent=10)])
    assert (
        line
        == f"speedcheck,provider=my\\ lab,status=ok download_mbps=480.5,bytes_sent=10,bytes_received=0,duration_s=0 {int(TS.timestamp() * 1e9)}"
    )
    assert ",status=error " in output.to_influx(
        [SpeedResult.failed("x", M, "timeout", "slow", timestamp=TS)]
    )


def test_run_prometheus_and_influx_flags(monkeypatch, capsys):
    async def fake_run_many(names, opts, progress, registry):
        return [r(download_mbps=100.0)]

    monkeypatch.setattr(cli, "run_many", fake_run_many)
    with pytest.raises(SystemExit):
        cli.main(["run", "-q", "--prometheus"])
    assert "speedcheck_download_mbps" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["run", "-q", "--influx"])
    assert capsys.readouterr().out.startswith("speedcheck,provider=cloudflare")


# --- ISP plan ---------------------------------------------------------------------------


def test_parse_and_store_plan(tmp_path):
    from speedcheck.plan import Plan, load_plan, parse_plan, save_plan

    assert parse_plan("500/50") == Plan(500, 50)
    assert parse_plan(" 1000 / 35.5 ") == Plan(1000, 35.5)
    with pytest.raises(ValueError):
        parse_plan("fast")
    path = save_plan(Plan(500, 50), tmp_path / "plan.json")
    assert load_plan(path) == Plan(500, 50)
    assert load_plan(tmp_path / "missing.json") is None


def test_delivery_uses_best_result_per_run_and_time_buckets(tmp_path):
    from speedcheck.plan import Plan, delivery

    with History(tmp_path / "h.sqlite3") as store:
        # Same run (same minute): best download counts once.
        store.add(
            [
                r(download_mbps=250.0, upload_mbps=25.0),
                r("mlab", download_mbps=450.0, upload_mbps=50.0),
            ]
        )
        later = datetime(2026, 12, 21, 3, 0, tzinfo=UTC)
        store.add(
            [
                SpeedResult(
                    provider="cloudflare",
                    method=M,
                    timestamp=later,
                    download_mbps=500.0,
                    upload_mbps=40.0,
                )
            ]
        )
        store.add([SpeedResult.failed("x", M, "timeout", "slow", timestamp=later)])
        report = delivery(store.rows(), Plan(500, 50))
    assert report["overall"]["runs"] == 2
    assert report["overall"]["download_pct"] == 95.0  # median of 90% and 100%
    assert sum(v["runs"] for k, v in report.items() if k != "overall") == 2


def test_plan_command_and_history_report(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["plan"])
    assert exc.value.code == 0 and "no plan saved" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        cli.main(["plan", "fast"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit):
        cli.main(["plan", "500/50"])
    assert "500/50 Mbps" in capsys.readouterr().out

    async def fake_run_many(names, opts, progress, registry):
        return [r(download_mbps=400.0, upload_mbps=45.0)]

    monkeypatch.setattr(cli, "run_many", fake_run_many)
    with pytest.raises(SystemExit):
        cli.main(["run", "-q", "--json"])
    capsys.readouterr()
    with pytest.raises(SystemExit):
        cli.main(["history"])
    out = capsys.readouterr().out
    assert "Share of your plan (500/50 Mbps)" in out and "down     80%" in out


# --- serve ----------------------------------------------------------------------------


def test_result_round_trips_through_history_json():
    full = r(
        download_mbps=1.0,
        server=ServerInfo(name="s"),
        client=ClientInfo(ip_version=4),
        error=ErrorInfo("invalid", "x"),
        status="partial",
    )
    assert result_from_dict(full.to_dict()) == full


def test_metrics_endpoint_serves_latest_per_provider(tmp_path):
    db = tmp_path / "h.sqlite3"
    with History(db) as store:
        store.add([r(download_mbps=100.0), r("mlab", download_mbps=200.0)])
        store.add([r(download_mbps=300.0)])
        latest = {x.provider: x.download_mbps for x in latest_per_provider(store)}
    assert latest == {"cloudflare": 300.0, "mlab": 200.0}

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(str(db)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
        assert 'speedcheck_download_mbps{provider="cloudflare"} 300' in body
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/other", timeout=5)
    finally:
        server.shutdown()
        server.server_close()
