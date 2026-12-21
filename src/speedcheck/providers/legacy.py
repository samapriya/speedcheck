"""Adapters for the 0.0.x providers that drive a real web page.

The old functions print progress and JSON to stdout; here that output is sent
to stderr, so ``--json`` keeps a clean stdout, and their return values are
mapped into ``SpeedResult``.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import sys
from typing import Any

from ..errors import MeasurementInvalid, ProviderSetupRequired, ProviderTimeout, ProviderUnavailable
from ..models import Method, ServerInfo, SpeedResult
from ..timing import Stopwatch
from .base import (
    Availability,
    Capability,
    ProgressCallback,
    ProgressEvent,
    Provider,
    Requirement,
    RunOptions,
    no_progress,
)

_UNITS = {"bps": 1e-6, "kbps": 1e-3, "mbps": 1.0, "gbps": 1e3}


def to_mbps(value: Any, unit: str | None) -> float | None:
    """Convert a scraped number plus unit (``Kbps``/``Mbps``/``Gbps``) to Mbps."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN from Number('') in the browser
        return None
    factor = _UNITS.get((unit or "mbps").strip().lower())
    return None if factor is None else number * factor


def _optional_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number


class _LegacyProvider(Provider):
    module: str
    function: str

    def available(self) -> Availability:
        try:
            importlib.import_module(self.module)
        except ImportError as exc:
            if exc.name == "playwright":
                return Availability(
                    False,
                    "setup_required",
                    'needs the browser extra: pip install "speedcheck[browser]", '
                    "then speedcheck setup",
                )
            return Availability(False, "setup_required", f"missing dependency: {exc.name}")
        return Availability.yes()

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        clock = Stopwatch()
        progress(ProgressEvent(self.name, "running", message="legacy provider"))
        func = getattr(importlib.import_module(self.module), self.function)

        def call() -> Any:
            with contextlib.redirect_stdout(sys.stderr):
                return func()

        try:
            raw = await asyncio.to_thread(call)
        except TimeoutError as exc:
            raise ProviderTimeout(str(exc)) from exc
        except ImportError as exc:
            raise ProviderSetupRequired(str(exc)) from exc
        except Exception as exc:
            if "Executable doesn't exist" in str(exc):
                raise ProviderSetupRequired(
                    "the Chromium browser is not installed; run `speedcheck setup`"
                ) from exc
            raise ProviderUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if raw is None:
            raise ProviderUnavailable(f"{self.name} returned no result")
        result = self.convert(raw)
        progress(ProgressEvent(self.name, "done"))
        return result.replace(duration_s=round(clock.elapsed, 3))

    def convert(self, raw: Any) -> SpeedResult:
        raise NotImplementedError


class FastProvider(_LegacyProvider):
    name = "fast"
    title = "Fast.com by Netflix (browser)"
    module = "speedcheck.speedtest_fast"
    function = "fast_speed_test"
    method = Method(name="fast-browser/0", transport="browser", aggregation="fast.com page result")
    capabilities = frozenset({Capability.DOWNLOAD, Capability.UPLOAD, Capability.IDLE_LATENCY})
    requires = frozenset({Requirement.BROWSER})

    def convert(self, raw: Any) -> SpeedResult:
        return SpeedResult(
            provider=self.name,
            method=self.method,
            download_mbps=to_mbps(raw.download_speed, raw.download_unit),
            upload_mbps=to_mbps(raw.upload_speed, raw.upload_unit),
            latency_idle_ms=_optional_float(raw.latency),
            latency_loaded_down_ms=_optional_float(raw.buffer_bloat),
            server=ServerInfo(name="Netflix Open Connect"),
            raw={"location": raw.user_location},
        )


class SpeedSmartProvider(_LegacyProvider):
    name = "speedsmart"
    title = "SpeedSmart (browser)"
    module = "speedcheck.speedtest_speedsmart"
    function = "speedsmart_speed_test"
    method = Method(
        name="speedsmart-browser/0", transport="browser", aggregation="speedsmart.net page result"
    )
    capabilities = frozenset(
        {Capability.DOWNLOAD, Capability.UPLOAD, Capability.IDLE_LATENCY, Capability.JITTER}
    )
    requires = frozenset({Requirement.BROWSER})

    def convert(self, raw: Any) -> SpeedResult:
        if "download_speed" not in raw:
            raise ProviderUnavailable("speedsmart.net did not finish the test")
        return SpeedResult(
            provider=self.name,
            method=self.method,
            download_mbps=_optional_float(raw.get("download_speed")),
            upload_mbps=_optional_float(raw.get("upload_speed")),
            latency_idle_ms=_optional_float(raw.get("ping_speed")),
            jitter_ms=_optional_float(raw.get("jitter")),
            server=ServerInfo(name=raw.get("server_name")),
            raw=dict(raw),
        )


class OpenSpeedTestProvider(_LegacyProvider):
    name = "openspeedtest"
    title = "OpenSpeedTest (browser) - known broken"
    module = "speedcheck.speedtest_openspeedtest"
    function = "openspeedtest_speed_test"
    method = Method(name="openspeedtest-browser/0", transport="browser", aggregation="page result")
    capabilities = frozenset({Capability.DOWNLOAD, Capability.UPLOAD})
    requires = frozenset({Requirement.BROWSER})
    reason = (
        "openspeedtest.com blocks automated (headless) browsers and its auto-start no "
        "longer runs the test"
    )

    def available(self) -> Availability:
        return Availability(False, "broken", self.reason)

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        raise ProviderUnavailable(self.reason)

    def convert(self, raw: Any) -> SpeedResult:  # pragma: no cover - never reached
        raise MeasurementInvalid("not supported")
