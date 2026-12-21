"""Ookla provider against a fake `speedtest` binary (a small Python script)."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap

import pytest

from speedcheck.errors import MeasurementInvalid, ProviderSetupRequired, ProviderUnavailable
from speedcheck.providers import ookla
from speedcheck.providers.base import RunOptions

# Shape of Ookla's --format=json result (values invented for the test).
RESULT = {
    "type": "result",
    "timestamp": "2026-01-15T15:00:00Z",
    "ping": {"jitter": 1.25, "latency": 18.4, "low": 17.9, "high": 20.1},
    "download": {
        "bandwidth": 62_500_000,
        "bytes": 700_000_000,
        "elapsed": 11_000,
        "latency": {"iqm": 45.5, "low": 20.0, "high": 300.0, "jitter": 8.0},
    },
    "upload": {
        "bandwidth": 5_000_000,
        "bytes": 60_000_000,
        "elapsed": 12_000,
        "latency": {"iqm": 120.25, "low": 20.0, "high": 600.0, "jitter": 30.0},
    },
    "packetLoss": 0.5,
    "isp": "Example Cable",
    "interface": {"externalIp": "198.51.100.4", "isVpn": False},
    "server": {
        "id": 1234,
        "host": "speedtest.example.net",
        "name": "Example ISP",
        "location": "Dallas, TX",
        "country": "United States",
    },
    "result": {"id": "abc", "url": "https://www.speedtest.net/result/c/abc", "persisted": True},
}


def fake_binary(tmp_path, body: str):
    script = tmp_path / "fake_speedtest.py"
    script.write_text(textwrap.dedent(body))
    if sys.platform == "win32":
        launcher = tmp_path / "speedtest.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher = tmp_path / "speedtest"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    return str(launcher)


def ookla_script(stdout_lines, exit_code=0, version="Speedtest by Ookla 1.2.0.84 (test)"):
    return f"""
        import sys, json
        if "--version" in sys.argv:
            print({version!r}); sys.exit(0)
        if "--format=json" not in sys.argv or "--progress=no" not in sys.argv:
            print("bad args", sys.argv, file=sys.stderr); sys.exit(9)
        for line in {stdout_lines!r}:
            print(line)
        sys.exit({exit_code})
    """


def run(coro):
    return asyncio.run(coro)


def test_parse_result_units_and_fields():
    f = ookla.parse_result(RESULT)
    assert f["download_mbps"] == 500.0  # 62.5 MB/s * 8
    assert f["upload_mbps"] == 40.0
    assert f["latency_idle_ms"] == 18.4 and f["jitter_ms"] == 1.25
    assert f["latency_loaded_down_ms"] == 45.5 and f["latency_loaded_up_ms"] == 120.25
    assert f["packet_loss_pct"] == 0.5
    assert f["client"].isp == "Example Cable" and f["client"].ip_version == 4
    assert f["server"].city == "Dallas, TX"
    assert f["raw"]["result_url"].endswith("/abc")
    no_loss = ookla.parse_result({**RESULT, "packetLoss": None})
    assert no_loss["packet_loss_pct"] is None
    with pytest.raises(MeasurementInvalid):
        ookla.parse_result({"type": "log"})


def test_run_with_fake_binary(tmp_path):
    binary = fake_binary(
        tmp_path,
        ookla_script(
            [json.dumps({"type": "log", "level": "info", "message": "hi"}), json.dumps(RESULT)]
        ),
    )
    events = []
    result = run(ookla.OoklaProvider(binary).run(RunOptions(), events.append))
    assert result.ok
    assert result.download_mbps == 500.0 and result.packet_loss_pct == 0.5
    assert result.bytes_received == 700_000_000
    assert events[-1].phase == "done"


def test_licence_not_accepted_is_setup_required(tmp_path):
    prompt = [
        "==============================================================================",
        "You may only use this Speedtest software and information generated",
        "from it for personal, non-commercial use, through a command line",
        "interface on a personal computer. Your use of this software is subject",
        "to the End User License Agreement, Terms of Use and Privacy Policy at",
        "these URLs:",
        "Do you accept the license? [type YES to accept]: ",
    ]
    binary = fake_binary(tmp_path, ookla_script(prompt, exit_code=1))
    with pytest.raises(ProviderSetupRequired, match="type YES"):
        run(ookla.OoklaProvider(binary).run(RunOptions()))


def test_error_log_and_missing_result(tmp_path):
    err = json.dumps({"type": "log", "level": "error", "message": "Cannot read: Socket error"})
    binary = fake_binary(tmp_path, ookla_script([err], exit_code=2))
    with pytest.raises(ProviderUnavailable, match="Socket error"):
        run(ookla.OoklaProvider(binary).run(RunOptions()))
    binary = fake_binary(tmp_path, ookla_script(["not json"], exit_code=3))
    with pytest.raises(ProviderUnavailable, match="exited 3"):
        run(ookla.OoklaProvider(binary).run(RunOptions()))


def test_server_option_and_direction_flags(tmp_path):
    p = ookla.OoklaProvider("/opt/speedtest")
    assert p.command(RunOptions(server="1234"))[-2:] == ["--server-id", "1234"]
    with pytest.raises(ProviderUnavailable, match="cannot skip"):
        run(p.run(RunOptions(upload=False)))


def test_find_binary_ignores_python_speedtest_cli(tmp_path, monkeypatch):
    python_cli = fake_binary(tmp_path, ookla_script([], version="speedtest-cli 2.1.3\nPython 3.12"))
    monkeypatch.setenv("SPEEDCHECK_OOKLA_BIN", python_cli)
    monkeypatch.setattr(ookla.shutil, "which", lambda name: None)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert ookla.find_binary() is None
    assert ookla.OoklaProvider().available().status == "setup_required"
    with pytest.raises(ProviderSetupRequired, match="winget"):
        run(ookla.OoklaProvider().run(RunOptions()))

    real = tmp_path / "real"
    real.mkdir()
    official = fake_binary(real, ookla_script([]))
    monkeypatch.setenv("SPEEDCHECK_OOKLA_BIN", official)
    assert ookla.find_binary() == official
    assert ookla.OoklaProvider().available().ok
