"""LibreQoS CLI provider: parsing real output, the subprocess path, and runner rules."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from speedcheck import cli, doctor
from speedcheck.errors import MeasurementInvalid, ProviderSetupRequired, ProviderUnavailable
from speedcheck.models import Method, SpeedResult
from speedcheck.providers import libreqos
from speedcheck.providers.base import Provider, RunOptions
from speedcheck.providers.libreqos import LibreQoSProvider, parse_result, split_documents
from speedcheck.runner import run_one

# A real `libreqos-test --json --no-submit` summary (client 0.1.20), start time removed.
SUMMARY = json.loads((Path(__file__).parent / "data" / "libreqos_summary.json").read_text())


def samples():
    """A small export in the client's shape: per-probe RTTs by phase, transfers."""
    rtts = {
        "baseline": [20.0, 22.0, 21.0, 25.0],
        "download": [100.0, 120.0, 140.0],
        "upload": [40.0, 50.0],
        "bidirectional": [150.0, 170.0],
    }
    lat = []
    t = 0
    for phase, values in rtts.items():
        for v in values:
            t += 100
            lat.append({"elapsedMs": t, "phase": phase, "rttMs": v, "counted": True, "loss": False})
    # Ramp-up probes and lost probes are not counted.
    lat.append({"elapsedMs": 1, "phase": "download", "rttMs": 900.0, "counted": False})
    lat.append({"elapsedMs": 2, "phase": "upload", "rttMs": None, "counted": True, "loss": True})
    return {
        "schemaVersion": 1,
        "sessionId": "not-kept",
        "summary": SUMMARY,
        "latencySamples": lat,
        "transferSamples": [
            {"direction": "download", "bytes": 1_000_000},
            {"direction": "download", "bytes": 500_000},
            {"direction": "upload", "bytes": 250_000},
        ],
    }


def test_parse_summary_without_samples():
    f = parse_result(SUMMARY)
    assert f["download_mbps"] == 400.0 and f["upload_mbps"] == 30.0
    assert f["latency_idle_ms"] == 25.0 and f["jitter_ms"] is None
    assert f["latency_loaded_down_ms"] is None  # no samples: no medians
    assert f["latency_loaded_p95_ms"] == 212.0  # LibreQoS's own worse-direction p95
    assert f["packet_loss_pct"] == 0.0
    raw = f["raw"]
    assert raw["grade"] == "C" and raw["grades"]["bidirectional"] == "C"
    assert raw["bloat_ms"] == {"download": 150.0, "upload": 60.0, "bidirectional": 140.0}
    assert raw["bidirectional"]["mbps"] == 420.0
    assert raw["qoo_scores"]["calls"] == 0.0 and raw["qoo_scores"]["streaming"] == 89.0
    assert raw["loaded_latency_increase_ms"]["p95_minus_idle"] == pytest.approx(187.0)
    assert raw["samples"] is False


def test_parse_with_samples_uses_probe_medians():
    f = parse_result(SUMMARY, samples())
    assert f["latency_idle_ms"] == 21.5  # median of baseline probes, not baselineRtt
    assert f["raw"]["baseline_rtt_ms"] == 25.0
    assert f["jitter_ms"] == 2.33  # mean |diff| of 20, 22, 21, 25: (2 + 1 + 4) / 3
    assert f["latency_loaded_down_ms"] == 120.0 and f["latency_loaded_up_ms"] == 45.0
    assert f["bytes_received"] == 1_500_000 and f["bytes_sent"] == 250_000
    assert f["raw"]["bidirectional"]["latency_median_ms"] == 160.0
    assert f["raw"]["loaded_latency_increase_ms"]["median_minus_idle"] == 98.5
    assert "not-kept" not in json.dumps(f["raw"])


def test_parse_rejects_output_without_throughput():
    with pytest.raises(MeasurementInvalid):
        parse_result({"totalGrade": "A"})


def test_split_documents():
    text = 'noise {"a": 1}\n\n{"b": {"c": [1, 2]}} trailing {broken'
    assert split_documents(text) == [{"a": 1}, {"b": {"c": [1, 2]}}]


# --- running the client ---------------------------------------------------------------


def fake_client(monkeypatch, stdout: str, code: int = 0, stderr: str = ""):
    """A provider whose command is a Python one-liner printing ``stdout``."""
    p = LibreQoSProvider(command=["libreqos-test"])
    script = (
        "import sys; sys.stdout.write(sys.argv[1]); sys.stderr.write(sys.argv[2]); "
        "sys.exit(int(sys.argv[3]))"
    )
    monkeypatch.setattr(
        p, "argv", lambda: [sys.executable, "-c", script, stdout, stderr, str(code)]
    )
    return p


def test_run_parses_summary_and_samples(monkeypatch):
    out = json.dumps(SUMMARY) + "\n" + json.dumps(samples())
    result = asyncio.run(fake_client(monkeypatch, out).run(RunOptions()))
    assert result.ok and result.provider == "libreqos"
    assert result.download_mbps == 400.0 and result.latency_loaded_down_ms == 120.0
    assert result.raw["samples"] is True


def test_run_with_samples_only(monkeypatch):
    result = asyncio.run(fake_client(monkeypatch, json.dumps(samples())).run(RunOptions()))
    assert result.upload_mbps == 30.0


def test_run_without_result_reports_the_error(monkeypatch):
    p = fake_client(monkeypatch, "", code=1, stderr="error: could not reach the test server\n")
    with pytest.raises(ProviderUnavailable, match=r"exited 1.*could not reach"):
        asyncio.run(p.run(RunOptions()))


def test_options_it_cannot_honour():
    p = LibreQoSProvider(command=["libreqos-test"])
    for opts, words in [
        (RunOptions(upload=False), "both directions"),
        (RunOptions(max_data_mb=100), "cannot cap"),
        (RunOptions(ip_version=6), "IPv4 or IPv6"),
    ]:
        with pytest.raises(ProviderUnavailable, match=words):
            asyncio.run(p.run(opts))


def test_not_installed():
    p = LibreQoSProvider()  # conftest: lookup finds nothing
    assert p.available().status == "setup_required"
    with pytest.raises(ProviderSetupRequired):
        asyncio.run(p.run(RunOptions()))


def test_argv_wraps_the_binary_in_a_shell_that_exports_samples():
    p = LibreQoSProvider(command=["wsl.exe", "-e", "/home/u/.local/bin/libreqos-test"])
    argv = p.argv()
    assert argv[:4] == ["wsl.exe", "-e", "sh", "-c"]
    assert argv[-1] == "/home/u/.local/bin/libreqos-test"
    assert "--no-submit" in argv[4] and "--export-samples" in argv[4]


def test_find_command_on_linux(monkeypatch, tmp_path):
    monkeypatch.undo()  # drop conftest's stub of find_command
    binary = tmp_path / "libreqos-test"
    binary.write_text("")
    monkeypatch.setattr(libreqos.sys, "platform", "linux")
    monkeypatch.setenv("SPEEDCHECK_LIBREQOS_BIN", str(binary))
    assert libreqos.find_command() == [str(binary)]
    monkeypatch.setenv("SPEEDCHECK_LIBREQOS_BIN", str(tmp_path / "missing"))
    assert libreqos.find_command() is None


def test_find_command_in_wsl(monkeypatch):
    import subprocess

    monkeypatch.undo()
    monkeypatch.delenv("SPEEDCHECK_LIBREQOS_BIN", raising=False)
    monkeypatch.setattr(libreqos.sys, "platform", "win32")
    monkeypatch.setattr(libreqos, "_wsl", lambda: "wsl.exe")
    answers = {"out": b"/home/u/.local/bin/libreqos-test\n", "code": 0}

    def fake_run(cmd, **kw):
        assert cmd[:4] == ["wsl.exe", "-e", "sh", "-c"]
        return subprocess.CompletedProcess(cmd, answers["code"], answers["out"], b"")

    monkeypatch.setattr(libreqos.subprocess, "run", fake_run)
    assert libreqos.find_command() == ["wsl.exe", "-e", "/home/u/.local/bin/libreqos-test"]
    answers.update(out=b"", code=1)
    assert libreqos.find_command() is None
    monkeypatch.setattr(libreqos, "_wsl", lambda: None)
    assert libreqos.find_command() is None


# --- runner, CLI and doctor -------------------------------------------------------------

M = Method(name="slow/1", transport="https", aggregation="x")


class SlowButAllowed(Provider):
    name = "slowpoke"
    title = "slow"
    method = M
    min_timeout_s = 2.0

    async def run(self, opts, progress=lambda e: None):
        await asyncio.sleep(0.3)
        return SpeedResult(provider=self.name, method=M, download_mbps=1.0)


def test_runner_gives_slow_providers_their_minimum_timeout():
    result = asyncio.run(run_one(SlowButAllowed(), RunOptions(timeout_s=0.05)))
    assert result.ok


def test_all_leaves_libreqos_out_even_when_installed(monkeypatch):
    monkeypatch.setattr(LibreQoSProvider, "_cached", ["libreqos-test"])
    seen = []

    async def fake_run_many(names, opts, progress, registry):
        seen.append(list(names))
        return []

    monkeypatch.setattr(cli, "run_many", fake_run_many)
    with pytest.raises(SystemExit):
        cli.main(["run", "--all", "--json", "-q"])
    assert "libreqos" not in seen[0] and "cloudflare" in seen[0]
    with pytest.raises(SystemExit):
        cli.main(["run", "libreqos", "--json", "-q"])
    assert seen[1] == ["libreqos"]


def test_doctor_check(monkeypatch):
    assert doctor.check_libreqos().status == "skip"
    monkeypatch.setattr(libreqos, "find_command", lambda: ["wsl.exe", "-e", "/x/libreqos-test"])
    check = doctor.check_libreqos()
    assert check.status == "pass" and "(in WSL)" in check.detail
