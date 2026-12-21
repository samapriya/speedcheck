"""`speedcheck monitor`: light probes between full tests, history, alerts.

* Light probes every ``probe_every_s`` (default 60 s): one ping to the default
  gateway and one zero-byte HTTPS request to Cloudflare's trace endpoint, a few
  kilobytes each, stored in the history ``probes`` table.
* A full test every ``every_s``, offset by up to 10% at random so many
  installs do not all test on the hour; results go to history and are checked
  against the thresholds.
* Alerts go to stderr and, with ``--webhook URL``, as a JSON POST; each rule
  alerts at most once per 15 minutes. Five lost internet probes in a row raise
  an "outage" alert, and the first answer after that a "recovered" one.
"""

from __future__ import annotations

import asyncio
import random
import re
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import __version__
from .history import History
from .models import SpeedResult
from .providers.base import RunOptions
from .thresholds import Thresholds, evaluate
from .timing import Stopwatch

ALERT_COOLDOWN_S = 15 * 60
OUTAGE_AFTER_LOST = 5
JITTER_SHARE = 0.10
INTERNET_PROBE_URL = "https://speed.cloudflare.com/cdn-cgi/trace"

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$")


def parse_duration(text: str) -> float:
    """``90``, ``90s``, ``30m``, ``2h``, ``1d`` to seconds."""
    match = _DURATION_RE.match(text)
    if not match:
        raise ValueError(f"not a duration: {text!r} (examples: 90s, 30m, 2h)")
    number, unit = float(match.group(1)), match.group(2) or "s"
    return number * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


RunMany = Callable[[Sequence[str], RunOptions], Awaitable[list[SpeedResult]]]
Probe = Callable[[], Awaitable[float | None]]
Notify = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class MonitorConfig:
    providers: Sequence[str]
    every_s: float
    probe_every_s: float = 60.0
    opts: RunOptions = field(default_factory=RunOptions)
    thresholds: Thresholds = field(default_factory=Thresholds)
    webhook: str | None = None
    max_cycles: int | None = None  # full tests to run before stopping (tests, --count)


class Monitor:
    def __init__(
        self,
        config: MonitorConfig,
        *,
        run_many: RunMany,
        history: History,
        probe_internet: Probe,
        probe_gateway: Probe,
        notify: Notify | None = None,
        out: Callable[[str], None] = print,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.config = config
        self.run_many = run_many
        self.history = history
        self.probe_internet = probe_internet
        self.probe_gateway = probe_gateway
        self.notify = notify
        self.out = out
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.clock = Stopwatch()
        self.last_alert: dict[str, float] = {}
        self.lost_in_a_row = 0
        self.in_outage = False
        self.full_tests = 0
        self.alerts: list[dict[str, Any]] = []

    # --- alerts ----------------------------------------------------------------------

    async def alert(self, rule: str, message: str, **extra: Any) -> None:
        now = self.clock.elapsed
        last = self.last_alert.get(rule)
        if last is not None and now - last < ALERT_COOLDOWN_S:
            return
        self.last_alert[rule] = now
        payload = {
            "source": "speedcheck",
            "version": __version__,
            "rule": rule,
            "message": message,
            "time": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            # Slack and Discord show "text" / "content"; ntfy shows the body.
            "text": f"speedcheck: {message}",
            "content": f"speedcheck: {message}",
            **extra,
        }
        self.alerts.append(payload)
        print(f"ALERT {rule}: {message}", file=sys.stderr)
        if self.notify:
            try:
                await self.notify(payload)
            except Exception as exc:  # a broken webhook must not stop monitoring
                print(f"webhook failed: {exc}", file=sys.stderr)

    # --- the two loops ---------------------------------------------------------------

    async def probe_once(self) -> None:
        internet = await self.probe_internet()
        gateway = await self.probe_gateway()
        now = datetime.now(UTC)
        self.history.add_probe("internet", internet, ts=now)
        self.history.add_probe("gateway", gateway, ts=now)
        if internet is None:
            self.lost_in_a_row += 1
            if self.lost_in_a_row >= OUTAGE_AFTER_LOST and not self.in_outage:
                self.in_outage = True
                await self.alert(
                    "outage",
                    f"no internet response for {self.lost_in_a_row} probes in a row"
                    + ("; your router still answers" if gateway is not None else ""),
                    router_answers=gateway is not None,
                )
        else:
            if self.in_outage:
                self.in_outage = False
                self.last_alert.pop("recovered", None)
                await self.alert("recovered", f"internet is back ({internet:.0f} ms)")
            self.lost_in_a_row = 0

    async def full_test(self) -> None:
        results = await self.run_many(self.config.providers, self.config.opts)
        self.history.add(results)
        self.full_tests += 1
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        for r in results:

            def f(v: float | None, unit: str) -> str:
                return "-" if v is None else f"{v:,.1f} {unit}"

            self.out(
                f"{stamp}  {r.provider:<12} down {f(r.download_mbps, 'Mbps'):>14}  "
                f"up {f(r.upload_mbps, 'Mbps'):>12}  idle {f(r.latency_idle_ms, 'ms'):>9}  {r.status}"
            )
        for breach in evaluate(results, self.config.thresholds):
            await self.alert(breach.rule, breach.describe(), value=breach.value, limit=breach.limit)
        failed = [r for r in results if r.status == "error"]
        if results and len(failed) == len(results):
            await self.alert(
                "all_failed",
                "every provider failed: "
                + "; ".join(f"{r.provider}: {r.error.message if r.error else '?'}" for r in failed),
            )

    def next_interval(self) -> float:
        spread = self.config.every_s * JITTER_SHARE
        return self.config.every_s + self.rng.uniform(-spread, spread)

    async def run(self) -> None:
        next_full = 0.0  # first full test straight away
        next_probe = 0.0
        while True:
            now = self.clock.elapsed
            if now >= next_probe:
                await self.probe_once()
                next_probe = now + self.config.probe_every_s
            if now >= next_full:
                await self.full_test()
                if self.config.max_cycles and self.full_tests >= self.config.max_cycles:
                    return
                next_full = self.clock.elapsed + self.next_interval()
            wait = max(0.0, min(next_probe, next_full) - self.clock.elapsed)
            await self.sleep(wait)


# --- real probes and webhook ------------------------------------------------------------


def make_internet_probe() -> tuple[Probe, Callable[[], Awaitable[None]]]:
    """Zero-byte HTTPS request on a kept-alive connection: about 1 kB per probe."""
    import httpx

    # httpx drops idle connections after 5 s by default, so a probe every minute
    # would pay for a new TCP + TLS handshake each time and read several times
    # too high. Keep the connection, and time the
    # second of two requests so a connection the server closed is reopened first.
    client = httpx.AsyncClient(
        timeout=5.0,
        headers={"User-Agent": f"speedcheck/{__version__}"},
        limits=httpx.Limits(keepalive_expiry=300),
    )

    async def probe() -> float | None:
        timings = []
        for _ in range(2):
            clock = Stopwatch()
            try:
                response = await client.get(INTERNET_PROBE_URL)
            except httpx.HTTPError:
                continue
            if response.status_code < 400:
                timings.append(clock.elapsed * 1e3)
        return round(min(timings), 2) if timings else None

    return probe, client.aclose


async def gateway_probe() -> float | None:
    from .gateway import gateway_latency

    _, ms = await asyncio.to_thread(gateway_latency, 1)
    return ms


def make_webhook(url: str) -> Notify:
    import httpx

    async def notify(payload: dict[str, Any]) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()

    return notify
