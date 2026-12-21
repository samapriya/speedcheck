"""Connection context parsers and the diagnosis rules."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from speedcheck import context, diagnose, output
from speedcheck.models import ConnectionInfo, Method, SpeedResult

M = Method(name="fake/1", transport="https", aggregation="fake")
WIFI = ConnectionInfo(
    interface="Wi-Fi", kind="wifi", adapter="RZ616 Wi-Fi 6E 160MHz", link_rate_mbps=866.7, vpn=False
)

NETSH = """
There is 1 interface on the system:

    Name                   : Wi-Fi
    Description            : RZ616 Wi-Fi 6E 160MHz
    State                  : connected
    SSID                   : HomeNetwork
    Radio type             : 802.11ax
    Band                   : 5 GHz
    Channel                : 44
    Receive rate (Mbps)    : 1201
    Transmit rate (Mbps)   : 960
    Signal                 : 82%
    Rssi                   : -58
"""


def r(provider="cloudflare", **kw):
    return SpeedResult(provider=provider, method=M, **kw)


# --- context parsers ----------------------------------------------------------------


def test_parse_netsh_wlan_and_never_records_ssid():
    info = context.parse_netsh_wlan(NETSH)
    assert info == {
        "wifi_standard": "802.11ax",
        "wifi_band": "5 GHz",
        "wifi_channel": 44,
        "wifi_signal_pct": 82,
        "wifi_rssi_dbm": -58,
        "link_rate_mbps": 1201.0,
    }
    assert "HomeNetwork" not in json.dumps(info)
    # Location permission missing: nothing parsed, nothing invented.
    assert set(
        context.parse_netsh_wlan("Network shell commands need location permission").values()
    ) == {None}


def test_band_from_channel():
    assert context.band_from_channel(6) == "2.4 GHz"
    assert context.band_from_channel(149) == "5 GHz"
    assert context.band_from_channel(None) is None


@pytest.mark.parametrize(
    ("name", "description", "media", "kind"),
    [
        ("Wi-Fi", "RZ616 Wi-Fi 6E 160MHz", "Native 802.11", "wifi"),
        ("Ethernet", "Realtek PCIe 2.5GbE", "802.3", "ethernet"),
        ("NordLynx", "NordLynx Tunnel", "IP", "vpn"),
        ("Tailscale", "Tailscale Tunnel", "IP", "vpn"),
        ("Cellular", "Mobile Broadband", "Wireless WAN", "cellular"),
        ("Odd", "Something", "IP", "other"),
    ],
)
def test_classify(name, description, media, kind):
    assert context.classify(name, description, media) == kind


def test_windows_context(monkeypatch):
    ps = json.dumps(
        {
            "name": "Wi-Fi",
            "description": "RZ616 Wi-Fi 6E 160MHz",
            "media": "Native 802.11",
            "rx": 866700000,
            "tx": 866700000,
        }
    )

    def fake_run(cmd, timeout=8.0):
        return ps if cmd[0] == "powershell" else NETSH

    monkeypatch.setattr(context, "_run", fake_run)
    info = context.windows_context()
    assert info.kind == "wifi" and info.vpn is False
    assert info.link_rate_mbps == 1201.0  # netsh's negotiated rate wins when available
    assert info.wifi_rssi_dbm == -58 and info.wifi_band == "5 GHz"
    monkeypatch.setattr(context, "_run", lambda cmd, timeout=8.0: "")
    assert context.windows_context() is None


def test_linux_parsers():
    assert (
        context.parse_ip_route_get("1.1.1.1 via 192.168.1.1 dev wlp2s0 src 192.168.1.20 uid 1000")
        == "wlp2s0"
    )
    assert context.parse_ip_route_get("unreachable") is None
    link = context.parse_iw_link(
        "Connected to aa:bb\n\tfreq: 5180\n\tsignal: -61 dBm\n\ttx bitrate: 866.7 MBit/s"
    )
    assert link == {"wifi_rssi_dbm": -61, "link_rate_mbps": 866.7, "wifi_band": "5 GHz"}
    assert context.parse_iw_link("freq: 2437")["wifi_band"] == "2.4 GHz"
    assert context.parse_iw_link("freq: 6115")["wifi_band"] == "6 GHz"


def test_macos_hardware_ports():
    text = "Hardware Port: Wi-Fi\nDevice: en0\nEthernet Address: x\n\nHardware Port: Thunderbolt Ethernet\nDevice: en5\n"
    assert context.parse_hardware_ports(text) == {"en0": "Wi-Fi", "en5": "Thunderbolt Ethernet"}


def test_connection_context_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("x")

    monkeypatch.setattr(context, "windows_context", boom)
    monkeypatch.setattr(context, "linux_context", boom)
    monkeypatch.setattr(context, "macos_context", boom)
    # conftest stubs connection_context for CLI tests; call the real one here.
    import importlib

    real = importlib.reload(context)
    monkeypatch.setattr(real, "windows_context", boom)
    monkeypatch.setattr(real, "linux_context", boom)
    monkeypatch.setattr(real, "macos_context", boom)
    assert real.connection_context() is None


# --- diagnosis rules ----------------------------------------------------------------


def titles(findings):
    return [f.title for f in findings]


def test_wifi_bottleneck_from_link_rate():
    # Today's real numbers: 866.7 Mbps link, best test 490 Mbps (usable ~563).
    found = diagnose.diagnose([r(download_mbps=490.0)], connection=WIFI)
    assert "Wi-Fi is likely the bottleneck" in titles(found)
    assert "866.7" in found[0].evidence
    # A plan above what the link can carry also triggers it, even with slow results.
    found = diagnose.diagnose([r(download_mbps=200.0)], connection=WIFI, plan_down=1000)
    assert "Wi-Fi is likely the bottleneck" in titles(found)
    assert any("cannot carry the full plan" in f.evidence for f in found)
    # Far below the link ceiling with no plan: not blamed on Wi-Fi.
    assert diagnose.diagnose([r(download_mbps=100.0)], connection=WIFI) == []


def test_weak_signal():
    weak = ConnectionInfo(kind="wifi", wifi_rssi_dbm=-75, wifi_band="2.4 GHz")
    found = diagnose.diagnose([r(download_mbps=50.0)], connection=weak)
    assert "Weak Wi-Fi signal" in titles(found) and "-75 dBm on 2.4 GHz" in found[0].evidence


def test_bufferbloat_levels():
    mild = [r(latency_idle_ms=25, latency_loaded_down_ms=40, latency_loaded_up_ms=50)]
    assert diagnose.bufferbloat_findings(mild) == []
    warn = [r(latency_idle_ms=25, latency_loaded_up_ms=91)]
    f = diagnose.bufferbloat_findings(warn)[0]
    assert f.severity == "warning" and "uploading" in f.title and "66 ms" in f.evidence
    bad = [r(latency_idle_ms=25, latency_loaded_down_ms=180)]
    assert diagnose.bufferbloat_findings(bad)[0].severity == "problem"


def test_router_findings():
    assert titles(diagnose.router_findings(12.0, WIFI)) == [
        "Wi-Fi adds latency before your traffic reaches the internet"
    ]
    wired = ConnectionInfo(kind="ethernet")
    assert diagnose.router_findings(7.0, wired)[0].severity == "warning"
    assert diagnose.router_findings(1.0, wired) == []
    assert diagnose.router_findings(None, WIFI) == []


def test_plan_spread_vpn_latency_loss():
    assert "You are getting 40% of your plan" in titles(
        diagnose.plan_findings([r(download_mbps=200.0)], 500, None)
    )
    assert diagnose.plan_findings([r(download_mbps=450.0)], 500, None) == []
    spread = diagnose.spread_findings([r(download_mbps=200.0), r("mlab", download_mbps=480.0)])
    assert "lowest: cloudflare" in spread[0].evidence
    vpn = ConnectionInfo(kind="vpn", adapter="NordLynx Tunnel")
    other = diagnose.other_findings([r(latency_idle_ms=80, packet_loss_pct=2.0)], vpn)
    assert titles(other) == [
        "Tests ran through a VPN",
        "High latency even on an idle line",
        "Packet loss",
    ]


def test_baseline_compares_same_provider_and_time_of_day():
    now = datetime.now(UTC)
    current = r(download_mbps=300.0, timestamp=now)
    history = [
        {
            "provider": "cloudflare",
            "status": "ok",
            "download_mbps": v,
            "timestamp": (now - timedelta(days=d)).isoformat(),
        }
        for d, v in ((1, 480.0), (2, 500.0), (3, 470.0))
    ]
    history.append(
        {"provider": "mlab", "status": "ok", "download_mbps": 10.0, "timestamp": now.isoformat()}
    )
    found = diagnose.baseline_findings([current], history)
    assert len(found) == 1 and "38% below your usual" in found[0].title
    assert "over 3" in found[0].evidence
    # Too few past runs: no claim.
    assert diagnose.baseline_findings([current], history[:2]) == []
    # Old runs (over 30 days) do not count.
    old = [{**h, "timestamp": (now - timedelta(days=40)).isoformat()} for h in history[:3]]
    assert diagnose.baseline_findings([current], old) == []


def test_findings_sorted_and_rendered():
    results = [
        r(download_mbps=490.0, latency_idle_ms=25, latency_loaded_up_ms=200, packet_loss_pct=0)
    ]
    found = diagnose.diagnose(results, connection=WIFI, gateway_ms=12.0)
    assert [f.severity for f in found] == sorted(
        (f.severity for f in found), key={"problem": 0, "warning": 1, "note": 2}.get
    )
    assert found[0].render().startswith("Problem: Bufferbloat while uploading.")


def test_connection_line_and_json():
    line = output.connection_line(
        ConnectionInfo(
            kind="wifi",
            wifi_standard="802.11ax",
            wifi_band="5 GHz",
            link_rate_mbps=1201,
            wifi_rssi_dbm=-58,
        ),
        "192.168.1.1",
        12.0,
    )
    assert (
        line
        == "Connection: Wi-Fi (802.11ax, 5 GHz, link 1201 Mbps, signal -58 dBm); router 192.168.1.1: 12 ms"
    )
    assert output.connection_line(None, None, None) is None
    findings = diagnose.diagnose(
        [r(download_mbps=490.0), r("mlab", download_mbps=480.0)], connection=WIFI
    )
    data = json.loads(
        output.to_json([r(download_mbps=490.0), r("mlab", download_mbps=480.0)], findings=findings)
    )
    assert data["diagnosis"][0]["title"] == "Wi-Fi is likely the bottleneck"
