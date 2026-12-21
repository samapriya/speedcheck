"""Gateway detection and Apple networkQuality parsing."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap

import pytest

from speedcheck import cli, gateway
from speedcheck.errors import ProviderSetupRequired, ProviderUnavailable
from speedcheck.providers.base import RunOptions
from speedcheck.providers.networkquality import NetworkQualityProvider, parse_output

WINDOWS_ROUTE = """
IPv4 Route Table
===========================================================================
Active Routes:
Network Destination        Netmask          Gateway       Interface  Metric
          0.0.0.0          0.0.0.0      10.0.0.1      10.0.0.50     50
          0.0.0.0          0.0.0.0    192.168.1.1   192.168.1.23     25
        127.0.0.0        255.0.0.0         On-link         127.0.0.1    331
===========================================================================
"""

PROC_NET_ROUTE = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    "eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
    "eth0\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n"
)

MAC_ROUTE = """   route to: default
destination: default
       mask: default
    gateway: 192.168.0.1
  interface: en0
"""


def test_gateway_parsers():
    assert gateway.parse_windows_route(WINDOWS_ROUTE) == "192.168.1.1"  # lowest metric
    assert gateway.parse_windows_route("nothing") is None
    assert gateway.parse_proc_net_route(PROC_NET_ROUTE) == "192.168.1.1"
    assert gateway.parse_proc_net_route("header only\n") is None
    assert gateway.parse_route_get(MAC_ROUTE) == "192.168.0.1"
    assert gateway.parse_route_get("no gateway here") is None


@pytest.mark.parametrize(
    ("text", "times"),
    [
        (
            "Reply from 192.168.1.1: bytes=32 time=12ms TTL=64\nReply from 192.168.1.1: bytes=32 time<1ms TTL=64",
            [12.0, 0.5],
        ),
        ("64 bytes from 192.168.1.1: icmp_seq=0 ttl=64 time=1.234 ms", [1.234]),
        ("Request timed out.", []),
    ],
)
def test_parse_ping(text, times):
    assert gateway.parse_ping(text) == times


def test_ping_command_per_platform(monkeypatch):
    monkeypatch.setattr(gateway.sys, "platform", "win32")
    assert gateway.ping_command("10.0.0.1", 3)[:3] == ["ping", "-n", "3"]
    monkeypatch.setattr(gateway.sys, "platform", "linux")
    assert "-W" in gateway.ping_command("10.0.0.1", 3)
    monkeypatch.setattr(gateway.sys, "platform", "darwin")
    assert "-t" in gateway.ping_command("10.0.0.1", 3)


@pytest.mark.real_gateway
def test_gateway_latency_pipeline(monkeypatch):
    monkeypatch.setattr(gateway, "default_gateway", lambda: "192.168.1.1")
    monkeypatch.setattr(gateway, "_run", lambda cmd, timeout=5: "time=2ms\ntime=4ms\ntime=3ms")
    assert gateway.gateway_latency(3) == ("192.168.1.1", 3.0)
    monkeypatch.setattr(gateway, "_run", lambda cmd, timeout=5: "Request timed out.")
    assert gateway.gateway_latency(3) == ("192.168.1.1", None)
    monkeypatch.setattr(gateway, "default_gateway", lambda: None)
    assert gateway.gateway_latency(3) == (None, None)


def test_run_adds_gateway_latency(monkeypatch, capsys):
    from speedcheck.models import Method, SpeedResult

    async def fake_run_many(names, opts, progress, registry):
        return [SpeedResult(provider="cloudflare", method=Method("m", "t", "a"))]

    monkeypatch.setattr(cli, "run_many", fake_run_many)
    monkeypatch.setattr("speedcheck.gateway.gateway_latency", lambda count=5: ("192.168.1.1", 2.5))
    with pytest.raises(SystemExit):
        cli.main(["run", "--json", "-q"])
    assert json.loads(capsys.readouterr().out)["latency_gateway_ms"] == 2.5
    with pytest.raises(SystemExit):
        cli.main(["run", "-q"])
    assert "router 192.168.1.1: 2.5 ms" in capsys.readouterr().out
    called = []
    monkeypatch.setattr(
        "speedcheck.gateway.gateway_latency", lambda count=5: called.append(1) or (None, None)
    )
    with pytest.raises(SystemExit):
        cli.main(["run", "--no-gateway", "--json", "-q"])
    assert called == []


# --- networkQuality ---------------------------------------------------------------

SONOMA = {
    "base_rtt": 18.5,
    "dl_flows": 12,
    "dl_throughput": 512_000_000,
    "ul_throughput": 41_000_000,
    "responsiveness": 1234.5,
    "interface_name": "en0",
}


def test_parse_output_variants():
    f = parse_output(json.dumps(SONOMA))
    assert f["rpm"] == 1234 and f["responsiveness_class"] == "good"
    assert f["download_mbps"] == 512.0 and f["upload_mbps"] == 41.0
    assert f["latency_idle_ms"] == 18.5 and f["client"].interface_type == "en0"
    split = parse_output(json.dumps({"dl_responsiveness": 900, "ul_responsiveness": 400}))
    assert split["rpm"] == 400 and split["responsiveness_class"] == "fair"
    assert parse_output("{}")["rpm"] is None
    with pytest.raises(ProviderUnavailable):
        parse_output("not json")
    with pytest.raises(ProviderUnavailable):
        parse_output("[1, 2]")


def _fake_nq(tmp_path, payload: str, code: int = 0) -> str:
    script = tmp_path / "nq.py"
    script.write_text(
        textwrap.dedent(f"""
        import sys
        assert sys.argv[1:] == ["-c"], sys.argv
        print({payload!r})
        sys.exit({code})
    """)
    )
    if sys.platform == "win32":
        launcher = tmp_path / "networkQuality.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher = tmp_path / "networkQuality"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    return str(launcher)


def test_networkquality_provider(tmp_path):
    binary = _fake_nq(tmp_path, json.dumps(SONOMA))
    p = NetworkQualityProvider(binary, platform="darwin")
    assert p.available().ok
    result = asyncio.run(p.run(RunOptions()))
    assert result.rpm == 1234 and result.download_mbps == 512.0

    failing = NetworkQualityProvider(_fake_nq(tmp_path, "{}", code=3), platform="darwin")
    with pytest.raises(ProviderUnavailable, match="exited 3"):
        asyncio.run(failing.run(RunOptions()))


def test_networkquality_not_on_windows_or_linux():
    p = NetworkQualityProvider("/usr/bin/networkQuality", platform="linux")
    assert p.available().status == "setup_required" and "macOS" in p.available().reason
    with pytest.raises(ProviderSetupRequired):
        asyncio.run(p.run(RunOptions()))
    missing = NetworkQualityProvider(None, platform="darwin")
    missing.binary = None
    assert missing.available().status == "setup_required"
