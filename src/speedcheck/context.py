"""Connection context: what kind of link the test ran over.

Recorded once per run and attached to every result, because most "why is it
slow" answers are local: Wi-Fi link rate, weak signal, a VPN in the path.

* Windows: the default route's adapter from ``Get-NetRoute``/``Get-NetAdapter``
  (type, description, link rate; no special permission). Signal, band and
  radio standard come from ``netsh wlan show interfaces``, which on current
  Windows 11 needs Location permission; without it those fields stay empty.
* Linux: ``ip route get``, ``/sys/class/net`` and ``iw dev <if> link``.
* macOS: ``route -n get default`` and ``networksetup -listallhardwareports``.

The Wi-Fi network name (SSID) is never recorded.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from .models import ConnectionInfo

VPN_HINTS = re.compile(
    r"vpn|wireguard|nordlynx|tailscale|zerotier|openvpn|tap-|tun|wintun|anyconnect|"
    r"globalprotect|fortinet|pulse secure|ppp|utun|wg\d",
    re.IGNORECASE,
)


def _run(cmd: list[str], timeout: float = 8.0) -> str:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout


def band_from_channel(channel: int | None) -> str | None:
    if channel is None:
        return None
    if 1 <= channel <= 14:
        return "2.4 GHz"
    if 32 <= channel <= 177:
        return "5 GHz"
    return None


def parse_netsh_wlan(text: str) -> dict[str, object]:
    """Fields from ``netsh wlan show interfaces`` (English output)."""

    def field(name: str) -> str | None:
        match = re.search(rf"^\s*{re.escape(name)}\s*:\s*(.+?)\s*$", text, re.MULTILINE)
        return match.group(1) if match else None

    def number(name: str) -> float | None:
        value = field(name)
        match = re.search(r"-?\d+(?:\.\d+)?", value or "")
        return float(match.group(0)) if match else None

    channel = number("Channel")
    band = field("Band")
    signal = number("Signal")
    rssi = number("Rssi")
    rates = [r for r in (number("Receive rate (Mbps)"), number("Transmit rate (Mbps)")) if r]
    return {
        "wifi_standard": field("Radio type"),
        "wifi_band": band or band_from_channel(int(channel) if channel else None),
        "wifi_channel": int(channel) if channel else None,
        "wifi_signal_pct": None if signal is None else int(signal),
        "wifi_rssi_dbm": None if rssi is None else int(rssi),
        "link_rate_mbps": max(rates) if rates else None,
    }


_WINDOWS_PS = (
    "$r = Get-NetRoute -DestinationPrefix 0.0.0.0/0 -ErrorAction SilentlyContinue | "
    "Sort-Object { $_.RouteMetric + $_.InterfaceMetric } | Select-Object -First 1; "
    "if ($r) { $a = Get-NetAdapter -InterfaceIndex $r.InterfaceIndex; "
    "[pscustomobject]@{ name = $a.Name; description = $a.InterfaceDescription; "
    "media = [string]$a.MediaType; physical = [string]$a.PhysicalMediaType; "
    "rx = $a.ReceiveLinkSpeed; tx = $a.TransmitLinkSpeed } | ConvertTo-Json -Compress }"
)


def classify(name: str, description: str, media: str) -> str:
    text = f"{name} {description}"
    if VPN_HINTS.search(text):
        return "vpn"
    lowered = f"{text} {media}".lower()
    # Cellular first: Windows calls mobile modems "Wireless WAN".
    if (
        "mobile" in lowered
        or "cellular" in lowered
        or "wwan" in lowered
        or "wireless wan" in lowered
    ):
        return "cellular"
    if "802.11" in lowered or "wi-fi" in lowered or "wireless" in lowered or "wlan" in lowered:
        return "wifi"
    if "802.3" in lowered or "ethernet" in lowered:
        return "ethernet"
    return "other"


def windows_context() -> ConnectionInfo | None:
    raw = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_PS])
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    kind = classify(data.get("name", ""), data.get("description", ""), data.get("media", ""))
    speeds = [v for v in (data.get("rx"), data.get("tx")) if isinstance(v, (int, float)) and v > 0]
    info = {
        "interface": data.get("name"),
        "kind": kind,
        "adapter": data.get("description"),
        "link_rate_mbps": round(max(speeds) / 1e6, 1) if speeds else None,
        "vpn": kind == "vpn",
    }
    if kind == "wifi":
        wlan = parse_netsh_wlan(_run(["netsh", "wlan", "show", "interfaces"]))
        info.update({k: v for k, v in wlan.items() if v is not None})
    return ConnectionInfo(**info)


def parse_ip_route_get(text: str) -> str | None:
    match = re.search(r"\bdev\s+(\S+)", text)
    return match.group(1) if match else None


def parse_iw_link(text: str) -> dict[str, object]:
    signal = re.search(r"signal:\s*(-?\d+)\s*dBm", text)
    rate = re.search(r"tx bitrate:\s*([\d.]+)\s*MBit/s", text)
    freq = re.search(r"freq:\s*(\d+)", text)
    band = None
    if freq:
        mhz = int(freq.group(1))
        band = "2.4 GHz" if mhz < 3000 else "5 GHz" if mhz < 5925 else "6 GHz"
    return {
        "wifi_rssi_dbm": int(signal.group(1)) if signal else None,
        "link_rate_mbps": float(rate.group(1)) if rate else None,
        "wifi_band": band,
    }


def linux_context() -> ConnectionInfo | None:
    dev = parse_ip_route_get(_run(["ip", "route", "get", "1.1.1.1"]))
    if not dev:
        return None
    base = Path("/sys/class/net") / dev
    if VPN_HINTS.search(dev):
        kind = "vpn"
    elif (base / "wireless").exists() or (base / "phy80211").exists():
        kind = "wifi"
    elif dev.startswith(("wwan", "rmnet", "usb")):
        kind = "cellular"
    elif (base / "device").exists():
        kind = "ethernet"
    else:
        kind = "other"
    info: dict[str, object] = {"interface": dev, "kind": kind, "vpn": kind == "vpn"}
    if kind == "wifi":
        info.update(
            {
                k: v
                for k, v in parse_iw_link(_run(["iw", "dev", dev, "link"])).items()
                if v is not None
            }
        )
    elif kind == "ethernet":
        try:
            speed = int((base / "speed").read_text().strip())
            if speed > 0:
                info["link_rate_mbps"] = float(speed)
        except (OSError, ValueError):
            pass
    return ConnectionInfo(**info)  # type: ignore[arg-type]


def parse_hardware_ports(text: str) -> dict[str, str]:
    """``networksetup -listallhardwareports``: device -> port name."""
    ports: dict[str, str] = {}
    port = None
    for line in text.splitlines():
        if line.startswith("Hardware Port:"):
            port = line.split(":", 1)[1].strip()
        elif line.startswith("Device:") and port:
            ports[line.split(":", 1)[1].strip()] = port
    return ports


def macos_context() -> ConnectionInfo | None:
    match = re.search(r"interface:\s*(\S+)", _run(["route", "-n", "get", "default"]))
    if not match:
        return None
    dev = match.group(1)
    port = parse_hardware_ports(_run(["networksetup", "-listallhardwareports"])).get(dev, "")
    kind = "vpn" if VPN_HINTS.search(dev) else classify(dev, port, "")
    return ConnectionInfo(interface=dev, kind=kind, adapter=port or None, vpn=kind == "vpn")  # type: ignore[arg-type]


def connection_context() -> ConnectionInfo | None:
    """Best effort; never raises."""
    try:
        if sys.platform == "win32":
            return windows_context()
        if sys.platform.startswith("linux"):
            return linux_context()
        if sys.platform == "darwin":
            return macos_context()
    except Exception:
        return None
    return None
