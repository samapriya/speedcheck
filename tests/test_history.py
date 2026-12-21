"""History store, `speedcheck history`, and threshold exit codes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from speedcheck import cli
from speedcheck.history import History, parse_since, sparkline
from speedcheck.models import Method, SpeedResult
from speedcheck.thresholds import Thresholds, evaluate

M = Method(name="fake/1", transport="https", aggregation="fake")
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def result(provider="cloudflare", hours=0, down=100.0, **kw):
    return SpeedResult(
        provider=provider,
        method=M,
        timestamp=T0 + timedelta(hours=hours),
        download_mbps=down,
        upload_mbps=kw.pop("up", 10.0),
        latency_idle_ms=kw.pop("lat", 20.0),
        **kw,
    )


def test_store_round_trip_and_filters(tmp_path):
    with History(tmp_path / "h.sqlite3") as h:
        assert h.schema_version == 1
        h.add([result(hours=0, down=100), result("mlab", hours=0, down=200)])
        h.add([result(hours=1, down=150), SpeedResult.failed("fast", M, "timeout", "slow")])
        rows = h.rows()
        assert [r.provider for r in rows][:3] == ["cloudflare", "mlab", "cloudflare"]
        assert rows[0].values["download_mbps"] == 100
        assert rows[-1].status == "error"
        assert [r.values["download_mbps"] for r in h.rows(providers=["cloudflare"])] == [100, 150]
        assert len(h.rows(last=2)) == 2
        assert len(h.rows(since=T0 + timedelta(minutes=30))) == 2  # the hour-1 result + the failure
        assert rows[0].result["provider"] == "cloudflare"  # full JSON kept

    # Reopening does not re-run migrations or lose data.
    with History(tmp_path / "h.sqlite3") as h:
        assert h.schema_version == 1 and len(h.rows()) == 4


def test_probes_and_pruning(tmp_path):
    with History(tmp_path / "h.sqlite3") as h:
        h.add_probe("gateway", 2.5, ts=datetime.now(UTC) - timedelta(days=40))
        h.add_probe("gateway", None)
        assert len(h.probes()) == 2
        assert h.prune_probes(30) == 1
        assert h.probes()[0][2] is None


def test_sparkline_and_since():
    assert sparkline([]) == "" and sparkline([None]) == ""
    assert sparkline([1, 2, 3, None, 8]) == "▁▂▃ █"
    assert sparkline([5, 5, 5]) == "▁▁▁"
    assert sparkline([0, 10], ascii_only=True) == "_@"
    assert parse_since("2026-12-01") == datetime(2026, 12, 1, tzinfo=UTC)
    assert datetime.now(UTC) - parse_since("7d") == pytest.approx(
        timedelta(days=7), abs=timedelta(seconds=5)
    )
    assert parse_since("2026-12-01T10:00:00Z").hour == 10
    assert parse_since("12h") < datetime.now(UTC)


def test_thresholds_use_the_median_of_successful_results():
    results = [result(down=50), result("mlab", down=300), result("fast", down=400, up=5, lat=80)]
    limits = Thresholds(min_download_mbps=100, min_upload_mbps=20, max_latency_ms=30)
    rules = {b.rule: b for b in evaluate(results, limits)}
    assert "min_download_mbps" not in rules  # median 300 passes despite one 50
    assert rules["min_upload_mbps"].value == 10
    assert "max_latency_ms" not in rules  # median 20
    assert "below the limit of 20" in rules["min_upload_mbps"].describe()
    rpm = [result("rpm", rpm=250)]
    assert evaluate(rpm, Thresholds(min_rpm=300))[0].rule == "min_rpm"
    assert evaluate(results, Thresholds()) == [] and not Thresholds().any
    assert Thresholds(max_latency_ms=1).any


@pytest.fixture
def fake_run(monkeypatch):
    def install(results):
        async def fake_run_many(names, opts, progress, registry):
            return results

        monkeypatch.setattr(cli, "run_many", fake_run_many)

    return install


def run_cli(*argv):
    with pytest.raises(SystemExit) as exc:
        cli.main(list(argv))
    return exc.value.code


def test_run_saves_history_and_history_command(fake_run, capsys):
    fake_run([result(down=111.0)])
    assert run_cli("run", "-q", "--json") == 0
    fake_run([result(down=222.0)])
    assert run_cli("run", "-q", "--json", "--no-history") == 0
    capsys.readouterr()

    assert run_cli("history") == 0
    out = capsys.readouterr().out
    assert "111.0" in out and "222.0" not in out and "1 results from" in out

    assert run_cli("history", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["download_mbps"] == 111.0

    assert run_cli("history", "--csv") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("timestamp,provider") and "111.0" in lines[1]


def test_history_empty_message(capsys):
    assert run_cli("history") == 0
    assert "No results yet" in capsys.readouterr().out


def test_threshold_exit_code(fake_run, capsys):
    fake_run([result(down=80.0)])
    assert run_cli("run", "-q", "--json", "--min-download", "100") == cli.EXIT_THRESHOLD
    assert "download 80 Mbps is below the limit of 100 Mbps" in capsys.readouterr().err
    assert run_cli("run", "-q", "--json", "--min-download", "50") == 0
    fake_run([SpeedResult.failed("cloudflare", M, "timeout", "slow")])
    # All providers failed: that is exit 1, not a threshold breach.
    assert run_cli("run", "-q", "--json", "--min-download", "50") == cli.EXIT_ALL_FAILED


def test_history_write_failure_does_not_lose_the_result(fake_run, monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("speedcheck.history.History.__init__", boom)
    fake_run([result(down=99.0)])
    assert run_cli("run", "-q", "--json") == 0
    assert json.loads(capsys.readouterr().out)["download_mbps"] == 99.0
