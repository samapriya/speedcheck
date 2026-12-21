"""The provider interface. Providers measure and return; they never print."""

from __future__ import annotations

import abc
import enum
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, Literal

from ..models import Method, SpeedResult


class Capability(enum.StrEnum):
    DOWNLOAD = "download"
    UPLOAD = "upload"
    IDLE_LATENCY = "idle_latency"
    JITTER = "jitter"
    LOADED_LATENCY = "loaded_latency"
    RPM = "rpm"
    LOSS = "loss"
    TCP_RETRANSMITS = "tcp_retransmits"
    CUSTOM_SERVER = "custom_server"  # --server is a server to test (a host or URL)
    SITE_CHOICE = "site_choice"  # --server picks from the provider's own sites (a region...)


class Requirement(enum.StrEnum):
    BROWSER = "browser"
    OOKLA_BINARY = "ookla_binary"
    LIBREQOS_BINARY = "libreqos_binary"
    MACOS = "macos"
    HTTP2 = "http2"
    SERVER = "server"  # only runs with --server


@dataclass(frozen=True, slots=True)
class RunOptions:
    download: bool = True
    upload: bool = True
    timeout_s: float = 60.0
    ip_version: Literal[4, 6] | None = None
    server: str | None = None
    max_data_mb: float | None = None


@dataclass(frozen=True, slots=True)
class ProgressEvent:
    provider: str
    phase: str  # "setup", "latency", "download", "upload", "done"
    mbps: float | None = None
    fraction: float | None = None  # 0..1 within the phase, when known
    message: str | None = None


ProgressCallback = Callable[[ProgressEvent], None]


def no_progress(_: ProgressEvent) -> None:
    return None


@dataclass(frozen=True, slots=True)
class Availability:
    """Result of the cheap, offline ``available()`` check."""

    ok: bool
    status: Literal["ok", "unreliable", "setup_required", "broken"] = "ok"
    reason: str | None = None

    @classmethod
    def yes(cls) -> Availability:
        return cls(True)


class Provider(abc.ABC):
    name: ClassVar[str]
    title: ClassVar[str]  # one line for `speedcheck list`
    method: ClassVar[Method]
    capabilities: ClassVar[frozenset[Capability]] = frozenset()
    requires: ClassVar[frozenset[Requirement]] = frozenset()
    # A test that cannot finish sooner gets at least this long, whatever --timeout says.
    min_timeout_s: ClassVar[float | None] = None
    # Too long or too heavy to run unasked: `run --all` leaves it out.
    explicit_only: ClassVar[bool] = False

    def available(self) -> Availability:
        """Cheap check with no network access."""
        return Availability.yes()

    @abc.abstractmethod
    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        """Measure. Raise a ``SpeedcheckError`` subclass on failure."""
