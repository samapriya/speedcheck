"""Provider registry: built-ins plus third-party plugins.

Plugins register a ``Provider`` subclass in the ``speedcheck.providers``
entry-point group::

    [project.entry-points."speedcheck.providers"]
    myisp = "speedcheck_myisp:MyIspProvider"

Everything is imported lazily, so ``speedcheck -h`` never loads Playwright,
httpx or a plugin. A plugin that fails to import is listed with status
"load error" and never breaks the CLI.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from importlib.metadata import entry_points

from .errors import UnknownProvider
from .providers.base import Availability, Provider

ENTRY_POINT_GROUP = "speedcheck.providers"

# name -> "module:Class"; order is the order of `run --all` and `list`.
BUILTINS: dict[str, str] = {
    "cloudflare": "speedcheck.providers.cloudflare:CloudflareProvider",
    "mlab": "speedcheck.providers.mlab_ndt7:MLabNdt7Provider",
    "librespeed": "speedcheck.providers.librespeed:LibreSpeedProvider",
    "datacenter": "speedcheck.providers.datacenter:DatacenterProvider",
    "rpm": "speedcheck.providers.responsiveness:ResponsivenessProvider",
    "networkquality": "speedcheck.providers.networkquality:NetworkQualityProvider",
    "fast": "speedcheck.providers.legacy:FastProvider",
    "speedsmart": "speedcheck.providers.legacy:SpeedSmartProvider",
    "ookla": "speedcheck.providers.ookla:OoklaProvider",
    "libreqos": "speedcheck.providers.libreqos:LibreQoSProvider",
    "openspeedtest": "speedcheck.providers.legacy:OpenSpeedTestProvider",
}

DEFAULT_PROVIDER = "cloudflare"


@dataclass(frozen=True, slots=True)
class Entry:
    name: str
    target: str  # "module:Class"
    builtin: bool


def _load_class(target: str) -> type[Provider]:
    module_name, _, attr = target.partition(":")
    cls = getattr(importlib.import_module(module_name), attr)
    if not (isinstance(cls, type) and issubclass(cls, Provider)):
        raise TypeError(f"{target} is not a speedcheck Provider")
    return cls


class Registry:
    def __init__(self, builtins: dict[str, str] | None = None, *, plugins: bool = True) -> None:
        self._entries: dict[str, Entry] = {
            name: Entry(name, target, True) for name, target in (builtins or BUILTINS).items()
        }
        if plugins:
            for ep in entry_points(group=ENTRY_POINT_GROUP):
                # Built-ins win on a name clash.
                self._entries.setdefault(ep.name, Entry(ep.name, ep.value, False))

    def names(self) -> list[str]:
        return list(self._entries)

    def entry(self, name: str) -> Entry:
        try:
            return self._entries[name]
        except KeyError:
            raise UnknownProvider(
                f"unknown provider {name!r}; choose from: {', '.join(self.names())}"
            ) from None

    def get_class(self, name: str) -> type[Provider]:
        return _load_class(self.entry(name).target)

    def create(self, name: str) -> Provider:
        return self.get_class(name)()

    def describe(self, name: str) -> tuple[type[Provider] | None, Availability]:
        """Class (or None) and availability, without raising for broken plugins."""
        try:
            cls = self.get_class(name)
        except Exception as exc:
            return None, Availability(False, "broken", f"load error: {exc}")
        try:
            return cls, cls().available()
        except Exception as exc:
            return cls, Availability(False, "broken", f"availability check failed: {exc}")
