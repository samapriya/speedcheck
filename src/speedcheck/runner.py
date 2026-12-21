"""Run providers with deadlines and turn every failure into a result.

Providers run strictly one after another: concurrent tests share the
bottleneck and corrupt each other's numbers.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

from .errors import SpeedcheckError
from .models import ErrorInfo, Method, SpeedResult
from .providers.base import Capability, ProgressCallback, Provider, RunOptions, no_progress
from .registry import Registry
from .timing import Stopwatch

log = logging.getLogger("speedcheck")

COOLDOWN_S = 2.0
_UNKNOWN_METHOD = Method(name="unknown", transport="unknown", aggregation="unknown")


async def run_one(
    provider: Provider, opts: RunOptions, progress: ProgressCallback = no_progress
) -> SpeedResult:
    """Run one provider under ``opts.timeout_s``. Never raises for provider failures."""
    clock = Stopwatch()
    method = getattr(provider, "method", _UNKNOWN_METHOD)
    timeout_s = max(opts.timeout_s, getattr(provider, "min_timeout_s", None) or 0)
    try:
        async with asyncio.timeout(timeout_s):
            result = await provider.run(opts, progress)
    except SpeedcheckError as exc:
        log.debug("provider %s failed", provider.name, exc_info=True)
        return SpeedResult.failed(
            provider.name, method, exc.code, str(exc), duration_s=round(clock.elapsed, 3)
        )
    except TimeoutError:
        return SpeedResult.failed(
            provider.name,
            method,
            "timeout",
            f"did not finish within {timeout_s:g} s",
            duration_s=round(clock.elapsed, 3),
        )
    except Exception as exc:  # a bug in a provider must not abort a multi-provider run
        log.debug("provider %s raised an unexpected error", provider.name, exc_info=True)
        return SpeedResult.failed(
            provider.name,
            method,
            "unavailable",
            f"unexpected {type(exc).__name__}: {exc}",
            duration_s=round(clock.elapsed, 3),
        )
    return check_completeness(provider, opts, result)


def check_completeness(provider: Provider, opts: RunOptions, result: SpeedResult) -> SpeedResult:
    """An "ok" result must contain what was asked for.

    A provider that stopped early (time budget, data cap) may return without
    some measurements; that is "partial", and with nothing measured "error".
    """
    if result.status != "ok":
        return result
    wanted = []
    if opts.download and Capability.DOWNLOAD in provider.capabilities:
        wanted.append("download")
    if opts.upload and Capability.UPLOAD in provider.capabilities:
        wanted.append("upload")
    missing = [d for d in wanted if getattr(result, f"{d}_mbps") is None]
    if not missing:
        return result
    raw = result.raw if isinstance(result.raw, dict) else {}
    if raw.get("data_cap_reached"):
        code, why = "data_cap", f"the --max-data cap of {opts.max_data_mb:g} MB was reached"
    elif raw.get("stopped_early_for_time"):
        code, why = "timeout", f"the {opts.timeout_s:g} s --timeout left too little time"
    else:
        code, why = "invalid", "the provider returned no value"
    if len(missing) == len(wanted):
        return result.replace(status="error", error=ErrorInfo(code, f"nothing was measured: {why}"))
    return result.replace(
        status="partial", error=ErrorInfo(code, f"{' and '.join(missing)} not measured: {why}")
    )


async def run_many(
    names: Sequence[str],
    opts: RunOptions,
    progress: ProgressCallback = no_progress,
    *,
    registry: Registry | None = None,
    cooldown_s: float = COOLDOWN_S,
) -> list[SpeedResult]:
    registry = registry or Registry()
    results: list[SpeedResult] = []
    for i, name in enumerate(names):
        if i and cooldown_s:
            await asyncio.sleep(cooldown_s)
        cls, availability = registry.describe(name)
        if cls is None or availability.status in ("broken", "setup_required"):
            code = "setup_required" if availability.status == "setup_required" else "unavailable"
            method = getattr(cls, "method", _UNKNOWN_METHOD)
            results.append(
                SpeedResult.failed(name, method, code, availability.reason or availability.status)
            )
            continue
        results.append(await run_one(cls(), opts, progress))
    return results


def run(name: str = "cloudflare", **options: object) -> SpeedResult:
    """Run one provider synchronously. Options are ``RunOptions`` fields."""
    return asyncio.run(arun(name, **options))


async def arun(name: str = "cloudflare", **options: object) -> SpeedResult:
    opts = RunOptions(**options)  # type: ignore[arg-type]
    registry = Registry()
    registry.entry(name)  # raise UnknownProvider early
    return (await run_many([name], opts, registry=registry, cooldown_s=0))[0]
