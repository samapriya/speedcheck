"""Models, schema, timing maths, output renderers, registry and runner."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from speedcheck import output, timing
from speedcheck.errors import ProviderBlocked, UnknownProvider
from speedcheck.models import (
    SCHEMA_VERSION,
    ClientInfo,
    Method,
    ServerInfo,
    SpeedResult,
    json_schema,
)
from speedcheck.providers.base import Availability, Provider, RunOptions
from speedcheck.registry import BUILTINS, Registry
from speedcheck.runner import run_many, run_one

M = Method(name="fake/1", transport="https", aggregation="fake", streams_down=1)
ROOT = Path(__file__).resolve().parents[1]


# --- models -------------------------------------------------------------------------


def test_result_serialises_with_utc_timestamp():
    r = SpeedResult(
        provider="p",
        method=M,
        timestamp=datetime(2026, 1, 15, 12, 0, tzinfo=UTC),
        download_mbps=1.5,
        server=ServerInfo(name="s"),
        client=ClientInfo(ip_version=4),
    )
    d = json.loads(r.to_json())
    assert d["timestamp"] == "2026-01-15T12:00:00Z"
    assert d["upload_mbps"] is None  # unmeasured is None, never zero
    assert d["method"]["streams_down"] == 1
    assert d["schema_version"] == SCHEMA_VERSION


def test_timestamps_are_per_instance():
    a = SpeedResult(provider="a", method=M)
    b = SpeedResult(provider="b", method=M)
    assert a.timestamp <= b.timestamp
    assert a.timestamp.tzinfo is UTC


def test_failed_constructor():
    r = SpeedResult.failed("p", M, "timeout", "slow", duration_s=3.0)
    assert r.status == "error" and not r.ok
    assert r.error.code == "timeout"
    assert r.duration_s == 3.0


def test_committed_schema_matches_models():
    committed = json.loads((ROOT / "schema" / "speedresult-1.json").read_text())
    assert committed == json_schema(), "regenerate: python -m speedcheck.models > schema/..."


def test_schema_covers_every_field_and_validates_shape():
    schema = json_schema()
    sample = SpeedResult(provider="p", method=M).to_dict()
    assert set(schema["required"]) == set(sample)
    assert schema["properties"]["status"] == {"enum": ["ok", "partial", "error"]}


# --- timing -------------------------------------------------------------------------


def test_percentile():
    assert timing.percentile([], 0.9) is None
    assert timing.percentile([5], 0.9) == 5
    assert timing.percentile([1, 2, 3, 4, 5], 0.5) == 3
    assert timing.percentile([10, 20], 0.9) == pytest.approx(19)
    assert timing.percentile([3, 1, 2], 0.0) == 1
    with pytest.raises(ValueError):
        timing.percentile([1], 1.5)


def test_median_jitter_trimmed_mean_mbps():
    assert timing.median([]) is None
    assert timing.median([3, 1, 2]) == 2
    assert timing.jitter([10]) is None
    assert timing.jitter([10, 10, 10]) == 0.0
    assert timing.jitter([10, 20, 10]) == 10
    assert timing.trimmed_mean([]) is None
    # 20 values, keep 95% -> drop the single worst
    assert timing.trimmed_mean([*[10.0] * 19, 1000.0]) == 10.0
    with pytest.raises(ValueError):
        timing.trimmed_mean([1], keep=0)
    assert timing.mbps(1_000_000, 1.0) == 8.0
    assert timing.mbps(1, 0) is None


def test_loaded_latency_summary():
    s = timing.loaded_latency(20.0, [30, 40, 50], [100, 200])
    assert s["latency_loaded_down_ms"] == 40 and s["latency_loaded_up_ms"] == 150
    assert s["latency_loaded_p95_ms"] == pytest.approx(195)  # worse direction's p95
    assert s["increase_median_ms"] == 130 and s["increase_p95_ms"] == pytest.approx(175)
    empty = timing.loaded_latency(None, [], [])
    assert set(empty.values()) == {None}


def test_stopwatch():
    sw = timing.Stopwatch()
    assert sw.elapsed >= 0
    sw.restart()
    assert sw.elapsed < 1


# --- output -------------------------------------------------------------------------


def _results():
    return [
        SpeedResult(provider="a", method=M, download_mbps=100, upload_mbps=10, latency_idle_ms=20),
        SpeedResult(provider="b", method=M, download_mbps=300, upload_mbps=30, latency_idle_ms=10),
        SpeedResult.failed("c", M, "blocked", "HTTP 403"),
    ]


def test_summary_uses_median_and_ignores_failures():
    s = output.summary(_results())
    assert s["download_mbps"] == {"median": 200, "min": 100, "max": 300, "n": 2}


def test_json_single_and_many():
    one = json.loads(output.to_json(_results()[:1]))
    assert one["provider"] == "a"
    many = json.loads(output.to_json(_results()))
    assert len(many["results"]) == 3 and many["summary"]["upload_mbps"]["median"] == 20


def test_csv():
    lines = output.to_csv(_results()).splitlines()
    assert lines[0].split(",")[:3] == ["timestamp", "provider", "status"]
    assert "blocked: HTTP 403" in lines[3]
    assert ",," in lines[3]  # None becomes empty, not 0


def test_table_ascii_fallback_for_legacy_code_pages():
    assert output.can_encode_box_drawing("utf-8")
    assert not output.can_encode_box_drawing("cp1252")
    assert not output.can_encode_box_drawing(None)
    assert not output.can_encode_box_drawing("no-such-codec")
    text = output.table(_results(), ascii_only=True)
    text.encode("cp1252")  # must not raise
    assert "+" in text and "─" not in text


def test_cli_table_survives_cp1252_stdout(monkeypatch):
    import io
    import subprocess
    import sys

    code = (
        "import sys, io\n"
        "sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')\n"
        "from speedcheck import output\n"
        "from speedcheck.models import Method, SpeedResult\n"
        "r = [SpeedResult(provider='a', method=Method(name='m', transport='t', aggregation='x'))]\n"
        "t = output.table(r, ascii_only=not output.can_encode_box_drawing(sys.stdout.encoding))\n"
        "print(t)\n"
        "sys.stdout.flush()\n"
        "sys.__stdout__.write('ok')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.stdout == "ok", result.stderr
    del io


def test_table_has_dash_for_unmeasured_and_summary_rows():
    text = output.table(_results())
    assert "median" in text and "spread" in text
    assert "c: HTTP 403" in text
    single = output.table([SpeedResult(provider="x", method=M)])
    assert "-" in single and "median" not in single


# --- registry -----------------------------------------------------------------------


class Good(Provider):
    name = "good"
    title = "ok"
    method = M

    async def run(self, opts, progress=lambda e: None):
        progress  # noqa: B018
        return SpeedResult(provider=self.name, method=self.method, download_mbps=1.0)


class Broken(Good):
    name = "broken"

    def available(self):
        return Availability(False, "broken", "site gone")


class Crashy(Good):
    name = "crashy"

    async def run(self, opts, progress=lambda e: None):
        raise KeyError("clientIp")


class Blocked(Good):
    name = "blocked"

    async def run(self, opts, progress=lambda e: None):
        raise ProviderBlocked("HTTP 429")


class Slow(Good):
    name = "slow"

    async def run(self, opts, progress=lambda e: None):
        await asyncio.sleep(5)


class NotAProvider:
    pass


def _registry(**extra):
    targets = {n: f"{__name__}:{c}" for n, c in extra.items()}
    return Registry(targets, plugins=False)


def test_builtin_registry_lists_all_providers():
    reg = Registry(plugins=False)
    assert reg.names() == list(BUILTINS)
    for name in reg.names():
        cls, availability = reg.describe(name)
        assert cls is not None and cls.name == name
        assert availability.status in {"ok", "unreliable", "broken", "setup_required"}


def test_registry_unknown_and_bad_targets():
    reg = _registry(good="Good", bogus="NotAProvider", missing="Nope")
    with pytest.raises(UnknownProvider):
        reg.entry("zzz")
    assert reg.describe("bogus")[1].status == "broken"
    assert "load error" in reg.describe("missing")[1].reason
    assert isinstance(reg.create("good"), Good)


def test_registry_loads_entry_point_plugins(monkeypatch):
    from importlib.metadata import EntryPoint

    eps = [EntryPoint("plug", f"{__name__}:Good", "speedcheck.providers")]
    monkeypatch.setattr("speedcheck.registry.entry_points", lambda group: eps)
    reg = Registry({"cloudflare": BUILTINS["cloudflare"]})
    assert reg.names() == ["cloudflare", "plug"]
    assert reg.entry("plug").builtin is False


# --- runner -------------------------------------------------------------------------


def run(coro):
    return asyncio.run(coro)


def test_run_one_converts_errors():
    opts = RunOptions(timeout_s=0.2)
    assert run(run_one(Good(), opts)).ok
    blocked = run(run_one(Blocked(), opts))
    assert blocked.error.code == "blocked"
    crashy = run(run_one(Crashy(), opts))
    assert crashy.error.code == "unavailable" and "KeyError" in crashy.error.message
    slow = run(run_one(Slow(), opts))
    assert slow.error.code == "timeout"


def test_ok_without_requested_numbers_is_corrected():
    from speedcheck.providers.base import Capability
    from speedcheck.runner import check_completeness

    class Both(Good):
        capabilities = frozenset({Capability.DOWNLOAD, Capability.UPLOAD})

    p = Both()
    empty = SpeedResult(provider="good", method=M, raw={"stopped_early_for_time": True})
    fixed = check_completeness(p, RunOptions(timeout_s=2), empty)
    assert fixed.status == "error" and fixed.error.code == "timeout"
    assert "nothing was measured" in fixed.error.message and "2 s" in fixed.error.message

    half = SpeedResult(
        provider="good", method=M, download_mbps=50.0, raw={"data_cap_reached": True}
    )
    fixed = check_completeness(p, RunOptions(max_data_mb=20), half)
    assert fixed.status == "partial" and fixed.error.code == "data_cap"
    assert fixed.error.message.startswith("upload not measured")

    # Upload not requested: nothing missing.
    assert check_completeness(p, RunOptions(upload=False), half).status == "ok"
    # No reason recorded.
    odd = check_completeness(p, RunOptions(), SpeedResult(provider="good", method=M))
    assert odd.error.code == "invalid"
    # Providers without the capability are not judged on it; failures pass through.
    assert check_completeness(Good(), RunOptions(), empty).status == "ok"
    failed = SpeedResult.failed("good", M, "blocked", "403")
    assert check_completeness(p, RunOptions(), failed) is failed


def test_run_many_sequential_and_skips_broken():
    reg = _registry(good="Good", broken="Broken", blocked="Blocked")
    results = run(run_many(["good", "broken", "blocked"], RunOptions(), registry=reg, cooldown_s=0))
    assert [r.status for r in results] == ["ok", "error", "error"]
    assert results[1].error.message == "site gone"


def test_public_api(monkeypatch):
    import speedcheck

    monkeypatch.setattr("speedcheck.runner.Registry", lambda: _registry(cloudflare="Good"))
    result = speedcheck.run("cloudflare", timeout_s=1)
    assert result.ok and result.download_mbps == 1.0
    with pytest.raises(UnknownProvider):
        speedcheck.run("nope")
