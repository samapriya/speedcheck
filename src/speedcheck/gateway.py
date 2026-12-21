"""Find the default gateway (your router) and measure latency to it.

Comparing gateway latency with internet latency separates local problems
(Wi-Fi, a busy LAN) from ISP problems. The system ``ping`` command is used
because ICMP sockets need administrator rights on most systems.
"""

from __future__ import annotations

import ipaddress
import re
import statistics
import subprocess
import sys
from pathlib import Path

_TIME_RE = re.compile(r"time\s*([=<])\s*([0-9.]+)\s*ms", re.IGNORECASE)


def _run(cmd: list[str], timeout: float = 5.0) -> str:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout


def _valid_ipv4(text: str) -> str | None:
    try:
        ip = ipaddress.IPv4Address(text)
    except ValueError:
        return None
    return None if ip.is_unspecified else str(ip)


def parse_windows_route(text: str) -> str | None:
    """``route print -4``: the line ``0.0.0.0  0.0.0.0  <gateway>  <iface>  <metric>``."""
    best: tuple[int, str] | None = None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "0.0.0.0" and parts[1] == "0.0.0.0":
            gw = _valid_ipv4(parts[2])
            if gw and parts[-1].isdigit():
                metric = int(parts[-1])
                if best is None or metric < best[0]:
                    best = (metric, gw)
    return best[1] if best else None


def parse_proc_net_route(text: str) -> str | None:
    """Linux ``/proc/net/route``: destination 00000000, gateway in little-endian hex."""
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 3 and fields[1] == "00000000" and fields[2] != "00000000":
            raw = bytes.fromhex(fields[2])[::-1]
            return str(ipaddress.IPv4Address(raw))
    return None


def parse_route_get(text: str) -> str | None:
    """macOS/BSD ``route -n get default``: a ``gateway: <ip>`` line."""
    match = re.search(r"gateway:\s*([0-9.]+)", text)
    return _valid_ipv4(match.group(1)) if match else None


def default_gateway() -> str | None:
    if sys.platform == "win32":
        return parse_windows_route(_run(["route", "print", "-4"]))
    if sys.platform.startswith("linux"):
        try:
            return parse_proc_net_route(Path("/proc/net/route").read_text())
        except OSError:
            return None
    return parse_route_get(_run(["route", "-n", "get", "default"]))


def parse_ping(text: str) -> list[float]:
    """Round-trip times in ms from ``ping`` output; ``time<1ms`` counts as 0.5 ms."""
    times = []
    for op, value in _TIME_RE.findall(text):
        number = float(value)
        times.append(number / 2 if op == "<" else number)
    return times


def ping_command(host: str, count: int) -> list[str]:
    if sys.platform == "win32":
        return ["ping", "-n", str(count), "-w", "1000", host]
    if sys.platform == "darwin":
        return ["ping", "-c", str(count), "-i", "0.2", "-t", "3", host]
    return ["ping", "-c", str(count), "-i", "0.2", "-W", "1", host]


def gateway_latency(count: int = 5) -> tuple[str | None, float | None]:
    """(gateway address, median RTT in ms). Either can be None."""
    gw = default_gateway()
    if gw is None:
        return None, None
    times = parse_ping(_run(ping_command(gw, count), timeout=count + 5))
    return gw, (round(statistics.median(times), 2) if times else None)
