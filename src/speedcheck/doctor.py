"""`speedcheck doctor`: check the environment and say how to fix what is wrong."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import platform
import shutil
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Literal

from . import __version__
from .timing import Stopwatch

Status = Literal["pass", "warn", "fail", "skip"]
PROBE_HOST = "speed.cloudflare.com"
PROBE_URL = f"https://{PROBE_HOST}/cdn-cgi/trace"


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: Status
    detail: str
    fix: str | None = None


def check_python() -> Check:
    return Check(
        "python",
        "pass",
        f"speedcheck {__version__} on Python {platform.python_version()} ({sys.platform})",
    )


def check_dns(host: str = PROBE_HOST) -> Check:
    clock = Stopwatch()
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        return Check("dns", "fail", f"cannot resolve {host}: {exc}", "check your DNS settings")
    families = sorted({"IPv6" if i[0] == socket.AF_INET6 else "IPv4" for i in infos})
    return Check(
        "dns", "pass", f"{host} resolves ({', '.join(families)}) in {clock.elapsed * 1e3:.0f} ms"
    )


async def _fetch(url: str, local_address: str | None) -> tuple[int, float]:
    import httpx

    transport = httpx.AsyncHTTPTransport(local_address=local_address) if local_address else None
    async with httpx.AsyncClient(transport=transport, timeout=5) as client:
        clock = Stopwatch()
        response = await client.get(url)
        return response.status_code, clock.elapsed


def check_https(family: Literal[4, 6]) -> Check:
    name = f"ipv{family}"
    local = "0.0.0.0" if family == 4 else "::"
    try:
        status, elapsed = asyncio.run(_fetch(PROBE_URL, local))
    except Exception as exc:
        if family == 6:
            return Check(
                name,
                "warn",
                f"no IPv6 connectivity ({type(exc).__name__})",
                "not required; `--ipv6` tests will fail until your network supports IPv6",
            )
        return Check(
            name,
            "fail",
            f"cannot reach {PROBE_URL}: {type(exc).__name__}: {exc}",
            "check your internet connection, proxy or firewall",
        )
    if status >= 400:
        return Check(name, "fail", f"{PROBE_URL} answered HTTP {status}")
    return Check(name, "pass", f"HTTPS over IPv{family} works ({elapsed * 1e3:.0f} ms)")


def check_browser() -> Check:
    if importlib.util.find_spec("playwright") is None:
        return Check(
            "browser",
            "skip",
            "browser extra not installed (needed only for fast, speedsmart, openspeedtest)",
            'pip install "speedcheck[browser]" && speedcheck setup',
        )
    code = (
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p: print(p.chromium.executable_path)\n"
    )
    try:
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
        )
    except subprocess.TimeoutExpired:
        return Check("browser", "warn", "Playwright did not answer within 60 s")
    path = out.stdout.strip()
    if out.returncode != 0 or not path:
        return Check(
            "browser", "fail", "Playwright is installed but not working", "speedcheck setup"
        )
    if not os.path.exists(path):
        return Check("browser", "fail", "Chromium is not installed", "speedcheck setup")
    return Check("browser", "pass", "Playwright and Chromium are installed")


def classify_speedtest_binary(version_output: str) -> Literal["ookla", "python", "unknown"]:
    text = version_output.lower()
    if "speedtest by ookla" in text:
        return "ookla"
    if "speedtest-cli" in text or "python" in text:
        return "python"
    return "unknown"


def _speedtest_kind(path: str) -> Literal["ookla", "python", "unknown"]:
    try:
        out = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return classify_speedtest_binary(out.stdout + out.stderr)


def check_ookla() -> Check:
    """Find Ookla's CLI the way the provider does (PATH, WinGet links folder,
    SPEEDCHECK_OOKLA_BIN), and separately warn when plain `speedtest` on PATH
    is the old Python tool, because then typing `speedtest` to accept Ookla's
    licence runs the wrong program."""
    from .providers.ookla import find_binary

    install = "install Ookla's official CLI from https://www.speedtest.net/apps/cli"
    official = find_binary()
    on_path = shutil.which("speedtest")
    shadowed = on_path is not None and _speedtest_kind(on_path) == "python"
    unshadow = (
        f"plain `speedtest` runs the old Python speedtest-cli at {on_path}; "
        "remove it with `pip uninstall speedtest-cli`"
    )
    if official is None:
        if shadowed:
            return Check("ookla", "warn", f"Ookla's CLI not found; {unshadow}", install)
        return Check("ookla", "skip", "Ookla's official `speedtest` CLI is not installed", install)
    if shadowed:
        return Check(
            "ookla",
            "warn",
            f"Ookla's CLI found at {official}, but {unshadow}",
            f"to accept Ookla's licence, run it by full path once: {official}",
        )
    return Check("ookla", "pass", f"Ookla's CLI found at {official}")


def check_libreqos() -> Check:
    """Find LibreQoS's test client the way the provider does (PATH, ~/.local/bin,
    SPEEDCHECK_LIBREQOS_BIN; inside WSL on Windows)."""
    from .providers.libreqos import INSTALL_HINT, find_command

    command = find_command()
    if command is None:
        return Check(
            "libreqos", "skip", "LibreQoS's `libreqos-test` client is not installed", INSTALL_HINT
        )
    where = " (in WSL)" if len(command) > 1 else ""
    return Check("libreqos", "pass", f"LibreQoS test client found at {command[-1]}{where}")


def check_gateway() -> Check:
    from .gateway import gateway_latency

    gw, ms = gateway_latency(count=3)
    if gw is None:
        return Check("gateway", "warn", "could not find your default gateway")
    if ms is None:
        return Check(
            "gateway", "warn", f"router {gw} does not answer ping", "some routers block ping"
        )
    status: Status = "pass" if ms < 10 else "warn"
    fix = None if ms < 10 else "a router ping over 10 ms usually means Wi-Fi; try a cable"
    return Check("gateway", status, f"router {gw} answers in {ms:g} ms", fix)


def run_checks() -> list[Check]:
    checks = [check_python(), check_dns(), check_gateway()]
    ipv4 = check_https(4)
    checks.append(ipv4)
    if ipv4.status == "pass":
        checks.append(check_https(6))
    else:
        checks.append(Check("ipv6", "skip", "skipped: no IPv4 connectivity"))
    checks += [check_browser(), check_ookla(), check_libreqos()]
    return checks


def as_dicts(checks: list[Check]) -> list[dict[str, str | None]]:
    return [asdict(c) for c in checks]


def render(checks: list[Check]) -> str:
    marks = {"pass": "ok  ", "warn": "warn", "fail": "FAIL", "skip": "skip"}
    width = max(len(c.name) for c in checks)
    lines = []
    for c in checks:
        lines.append(f"[{marks[c.status]}] {c.name:<{width}}  {c.detail}")
        if c.fix and c.status != "pass":
            lines.append(f"       {'':<{width}}  fix: {c.fix}")
    return "\n".join(lines)
