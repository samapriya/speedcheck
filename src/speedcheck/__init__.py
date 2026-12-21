"""speedcheck: run internet speed tests from the command line or from Python.

>>> import speedcheck
>>> result = speedcheck.run("cloudflare")          # doctest: +SKIP
>>> result.download_mbps, result.latency_idle_ms   # doctest: +SKIP
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

__author__ = "Samapriya Roy"
__email__ = "samapriya.roy@gmail.com"

try:
    __version__ = version("speedcheck")
except PackageNotFoundError:  # running from a source tree without installing
    __version__ = "0.0.0+unknown"

if TYPE_CHECKING:
    from .models import SpeedResult


def run(name: str = "cloudflare", **options: Any) -> SpeedResult:
    """Run one provider and return its ``SpeedResult``.

    Options are ``RunOptions`` fields: ``download``, ``upload``, ``timeout_s``,
    ``ip_version``, ``server``, ``max_data_mb``. Provider failures come back as
    a result with ``status="error"``; an unknown name raises ``UnknownProvider``.
    """
    from .runner import run as _run

    return _run(name, **options)


async def arun(name: str = "cloudflare", **options: Any) -> SpeedResult:
    """Async form of :func:`run`."""
    from .runner import arun as _arun

    return await _arun(name, **options)


__all__ = ["__version__", "arun", "run"]
