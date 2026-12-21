"""Datacenter test files: download speed to a chosen region.

Hosting companies publish large files at each site so customers can check
the route before renting a server. Downloading one shows the speed to that
region (for example, "how fast is my line to Frankfurt?"), which no
nearest-server speed test can tell you.

* ``--server`` picks the sites: a site key (``vultr-frankfurt``), a word that
  matches a company, city, country or region (``vultr``, ``tokyo``, ``de``,
  ``europe``), or the URL of any large file. Without it, every site is a
  candidate. The candidate with the lowest HTTP ping is used.
* Latency is an HTTP "ping": a one-byte ranged GET on a warm connection.
* Download: 4 streams for 10 s, the first 1.5 s discarded as TCP ramp-up;
  loaded latency is pinged on a separate connection every 400 ms.
* Download only: these sites accept no uploads.

Every URL in ``SITES`` supports ranged GETs. Not listed:
Linode and DigitalOcean (files retired), and Hetzner, which answers HTTP 429
to more than about one request a second; latency probes then fail and the
limit carries over into the next run. A Hetzner file still works as
``--server URL`` for an occasional download.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from .. import __version__
from ..errors import NoConnectivity, ProviderBlocked, ProviderTimeout, ProviderUnavailable
from ..models import Method, ServerInfo, SpeedResult
from ..timing import DataBudget, Stopwatch, jitter, loaded_latency, mbps, median
from .base import Capability, ProgressCallback, ProgressEvent, Provider, RunOptions, no_progress

STREAMS = 4
STREAM_DELAY_S = 0.2
TEST_SECONDS = 10.0
GRACE_S = 1.5
PING_COUNT = 10
SELECTION_PINGS = 3
SHORTLIST_SIZE = 5
SELECTION_CONCURRENCY = 10
SHORTLIST_TIMEOUT_S = 2.5
LOADED_PROBE_INTERVAL_S = 0.4
LOADED_MAX_POINTS = 20
MIN_FILE_BYTES = 10_000_000  # anything smaller is not a test file (e.g. an HTML page)


@dataclass(frozen=True, slots=True)
class Site:
    key: str  # "vultr-frankfurt"
    company: str
    city: str
    country: str  # ISO 3166 alpha-2
    region: str  # north-america, south-america, europe, asia, oceania, africa
    url: str

    def matches(self, word: str) -> bool:
        word = word.strip().lower()
        city = self.city.lower()
        return word in {
            self.key,
            self.company.lower(),
            city,
            city.replace(" ", "-"),
            self.country.lower(),
            self.region,
        } or (word in {"us", "usa"} and self.country == "US")


def _vultr(code: str, city: str, country: str, region: str) -> Site:
    return Site(
        f"vultr-{city.lower().replace(' ', '-')}",
        "Vultr",
        city,
        country,
        region,
        f"https://{code}-ping.vultr.com/vultr.com.100MB.bin",
    )


NA, SA, EU, AS, OC, AF = "north-america", "south-america", "europe", "asia", "oceania", "africa"

SITES: tuple[Site, ...] = (
    _vultr("nj-us", "New Jersey", "US", NA),
    _vultr("ga-us", "Atlanta", "US", NA),
    _vultr("il-us", "Chicago", "US", NA),
    _vultr("tx-us", "Dallas", "US", NA),
    _vultr("fl-us", "Miami", "US", NA),
    _vultr("wa-us", "Seattle", "US", NA),
    _vultr("lax-ca-us", "Los Angeles", "US", NA),
    _vultr("sjo-ca-us", "Silicon Valley", "US", NA),
    _vultr("tor-ca", "Toronto", "CA", NA),
    _vultr("mex-mx", "Mexico City", "MX", NA),
    _vultr("sao-br", "Sao Paulo", "BR", SA),
    _vultr("lon-gb", "London", "GB", EU),
    _vultr("ams-nl", "Amsterdam", "NL", EU),
    _vultr("par-fr", "Paris", "FR", EU),
    _vultr("fra-de", "Frankfurt", "DE", EU),
    _vultr("mad-es", "Madrid", "ES", EU),
    _vultr("sto-se", "Stockholm", "SE", EU),
    _vultr("waw-pl", "Warsaw", "PL", EU),
    _vultr("jnb-za", "Johannesburg", "ZA", AF),
    _vultr("bom-in", "Mumbai", "IN", AS),
    _vultr("sgp", "Singapore", "SG", AS),
    _vultr("hnd-jp", "Tokyo", "JP", AS),
    _vultr("sel-kor", "Seoul", "KR", AS),
    _vultr("syd-au", "Sydney", "AU", OC),
    _vultr("mel-au", "Melbourne", "AU", OC),
    Site("ovh-roubaix", "OVH", "Roubaix", "FR", EU, "https://proof.ovh.net/files/100Mb.dat"),
    Site("ovh-beauharnois", "OVH", "Beauharnois", "CA", NA, "https://proof.ovh.ca/files/100Mb.dat"),
)


def select_sites(spec: str | None) -> list[Site]:
    """Sites matching ``--server``: comma-separated words; every site if ``None``."""
    if not spec:
        return list(SITES)
    if "://" in spec:
        host = urlsplit(spec).netloc
        return [Site(host, host, "", "", "", spec)]
    words = [w for w in spec.split(",") if w.strip()]
    chosen = [s for s in SITES if any(s.matches(w) for w in words)]
    if not chosen:
        raise ProviderUnavailable(
            f"no datacenter site matches {spec!r}; try a company (vultr, ovh), "
            "a region (europe, asia, north-america, ...), a country code (de, jp), a city, "
            "a site key such as vultr-frankfurt, or the URL of a large file"
        )
    return chosen


@dataclass
class _Phase:
    clock: Stopwatch = field(default_factory=Stopwatch)
    total: int = 0
    counted: int = 0
    counted_since: float | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    loaded: list[float] = field(default_factory=list)
    ended_s: float | None = None  # clock reading when the transfer stopped


def _check(response: httpx.Response, site: Site) -> None:
    if response.status_code == 429:
        raise ProviderBlocked(f"{site.key} answered HTTP 429: it limits how often it may be asked")
    if response.status_code == 403:
        raise ProviderBlocked(f"{site.key} answered HTTP 403")
    if response.status_code >= 400:
        raise ProviderUnavailable(f"{site.key} answered HTTP {response.status_code}")


def _file_size(response: httpx.Response) -> int | None:
    content_range = response.headers.get("content-range", "")
    if "/" in content_range:
        with contextlib.suppress(ValueError):
            return int(content_range.rsplit("/", 1)[1])
    with contextlib.suppress(TypeError, ValueError):
        return int(response.headers.get("content-length"))
    return None


class DatacenterProvider(Provider):
    name = "datacenter"
    title = "Datacenter test files (Vultr, OVH): speed to a chosen region, download only"
    method = Method(
        name="static-file/1",
        transport="https",
        aggregation=(
            "bytes after 1.5 s ramp-up / time, 4 streams for 10 s; "
            "latency = median 1-byte ranged GET"
        ),
        streams_down=STREAMS,
    )
    capabilities = frozenset(
        {
            Capability.DOWNLOAD,
            Capability.IDLE_LATENCY,
            Capability.JITTER,
            Capability.LOADED_LATENCY,
            # Not CUSTOM_SERVER: `run --all --server X` hands X to every provider
            # that tests a given server, and an RPM or LibreSpeed host is not a site.
            Capability.SITE_CHOICE,
        }
    )

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sites: tuple[Site, ...] | None = None,
        test_seconds: float = TEST_SECONDS,
        grace_s: float = GRACE_S,
        stream_delay_s: float = STREAM_DELAY_S,
    ) -> None:
        self.transport = transport
        self.sites = sites
        self.test_seconds = test_seconds
        self.grace_s = grace_s
        self.stream_delay_s = stream_delay_s

    def _client(self, opts: RunOptions) -> httpx.AsyncClient:
        transport = self.transport
        if transport is None and opts.ip_version is not None:
            local = "0.0.0.0" if opts.ip_version == 4 else "::"
            transport = httpx.AsyncHTTPTransport(local_address=local)
        return httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=15.0, pool=5.0),
            headers={"User-Agent": f"speedcheck/{__version__}", "Accept-Encoding": "identity"},
            follow_redirects=True,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=64),
        )

    async def run(self, opts: RunOptions, progress: ProgressCallback = no_progress) -> SpeedResult:
        clock = Stopwatch()
        budget = DataBudget(opts.max_data_mb)
        if self.sites is not None and not opts.server:
            candidates = list(self.sites)
        else:
            candidates = select_sites(opts.server)
        try:
            async with self._client(opts) as client, self._client(opts) as probe_client:
                progress(ProgressEvent(self.name, "setup", message="choosing a site"))
                if len(candidates) == 1:
                    site = candidates[0]
                    await self._ping(client, site)  # open the connection, check the file
                else:
                    site = await self._choose(client, candidates)
                # The first request after selection may reopen a connection the
                # server closed (seen: 226 ms against a steady 117 ms); not counted.
                pings = [await self._ping(client, site) for _ in range(PING_COUNT + 1)][1:]
                progress(ProgressEvent(self.name, "latency"))
                down = None
                if opts.download:
                    # Open the probe connection now, on an idle line, so the first
                    # loaded probe does not time a TLS handshake (seen: 1.6 s).
                    with contextlib.suppress(httpx.HTTPError):
                        await self._ping(probe_client, site)
                    down = await self._download(client, probe_client, site, budget, progress)
        except (ProviderBlocked, ProviderUnavailable, NoConnectivity, ProviderTimeout):
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"datacenter request timed out: {exc!r}") from exc
        except httpx.ConnectError as exc:
            raise ProviderUnavailable(f"could not connect to the datacenter site: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"datacenter request failed: {exc!r}") from exc
        progress(ProgressEvent(self.name, "done"))

        speed = None
        if down is not None and down.counted_since is not None and down.ended_s is not None:
            value = mbps(down.counted, down.ended_s - down.counted_since)
            speed = None if value is None else round(value, 2)
        idle = median(pings)
        jit = jitter(pings)
        loaded = loaded_latency(idle, down.loaded if down else [], [])
        return SpeedResult(
            provider=self.name,
            method=self.method,
            download_mbps=speed,
            latency_idle_ms=None if idle is None else round(idle, 2),
            jitter_ms=None if jit is None else round(jit, 2),
            latency_loaded_down_ms=loaded["latency_loaded_down_ms"],
            latency_loaded_p95_ms=loaded["latency_loaded_p95_ms"],
            bytes_received=down.total if down else 0,
            duration_s=round(clock.elapsed, 3),
            server=ServerInfo(
                name=f"{site.company} {site.city}".strip() if site.city else site.key,
                host=urlsplit(site.url).netloc,
                city=site.city or None,
                country=site.country or None,
                colo=site.key,
            ),
            raw={
                "site": site.key,
                "region": site.region or None,
                "file_url": site.url,
                "candidates": len(candidates),
                "pings_ms": [round(p, 2) for p in pings],
                "data_cap_reached": budget.exhausted,
                "loaded_latency_increase_ms": {
                    "median_minus_idle": loaded["increase_median_ms"],
                    "p95_minus_idle": loaded["increase_p95_ms"],
                },
            },
        )

    # --- latency and site choice ---------------------------------------------------

    async def _ping(self, client: httpx.AsyncClient, site: Site) -> float:
        """Milliseconds for a one-byte ranged GET. Also checks it is a large file."""
        clock = Stopwatch()
        async with client.stream("GET", site.url, headers={"Range": "bytes=0-0"}) as response:
            elapsed = clock.elapsed * 1e3
            _check(response, site)
            size = _file_size(response)
            if response.status_code == 206:
                await response.aread()  # one byte; keeps the connection reusable
            # A 200 means the range was ignored: leave the body unread (the
            # connection is dropped) rather than download the whole file.
        if size is not None and size < MIN_FILE_BYTES:
            raise ProviderUnavailable(
                f"{site.url} is {size:,} bytes; the datacenter provider needs a test file "
                f"of at least {MIN_FILE_BYTES // 1_000_000} MB"
            )
        return elapsed

    async def _choose(self, client: httpx.AsyncClient, sites: list[Site]) -> Site:
        """Lowest HTTP ping wins: rank by a parallel first contact, then time the
        best five one at a time (concurrent timing in Python inflates every sample;
        see the LibreSpeed provider)."""
        sem = asyncio.Semaphore(SELECTION_CONCURRENCY)

        async def first_contact(site: Site) -> tuple[float, Site] | None:
            async with sem:
                try:
                    async with asyncio.timeout(SHORTLIST_TIMEOUT_S):
                        return await self._ping(client, site), site
                except Exception:
                    return None

        contacts = [c for c in await asyncio.gather(*(first_contact(s) for s in sites)) if c]
        if not contacts:
            raise NoConnectivity("no datacenter site answered")
        contacts.sort(key=lambda pair: pair[0])
        timed: list[tuple[float, Site]] = []
        for _, site in contacts[:SHORTLIST_SIZE]:
            try:
                async with asyncio.timeout(3):
                    samples = [await self._ping(client, site) for _ in range(SELECTION_PINGS)]
            except Exception:
                continue
            timed.append((min(samples), site))
        if not timed:
            raise ProviderUnavailable("no datacenter site answered a ping")
        return min(timed, key=lambda pair: pair[0])[1]

    # --- download ------------------------------------------------------------------

    async def _download(
        self,
        client: httpx.AsyncClient,
        probe_client: httpx.AsyncClient,
        site: Site,
        budget: DataBudget,
        progress: ProgressCallback,
    ) -> _Phase:
        phase = _Phase()

        def account(n: int) -> None:
            phase.total += n
            budget.add(n)
            if phase.clock.elapsed >= self.grace_s:
                if phase.counted_since is None:
                    phase.counted_since = phase.clock.elapsed
                else:
                    phase.counted += n
            if budget.exhausted:
                phase.stop.set()

        async def worker(i: int) -> None:
            await asyncio.sleep(i * self.stream_delay_s)
            while not phase.stop.is_set():
                async with client.stream("GET", site.url) as response:
                    _check(response, site)
                    async for chunk in response.aiter_raw():
                        account(len(chunk))
                        if phase.stop.is_set():
                            break
                        await asyncio.sleep(0)

        async def reporter() -> None:
            while not phase.stop.is_set():
                await asyncio.sleep(0.25)
                since = phase.counted_since
                rate = mbps(phase.counted, phase.clock.elapsed - since) if since else None
                fraction = min(phase.clock.elapsed / self.test_seconds, 1.0)
                progress(ProgressEvent(self.name, "download", mbps=rate, fraction=fraction))

        async def loaded_prober() -> None:
            while not phase.stop.is_set():
                await asyncio.sleep(LOADED_PROBE_INTERVAL_S)
                if phase.stop.is_set() or phase.clock.elapsed < self.grace_s:
                    continue
                try:
                    ms = await self._ping(probe_client, site)
                except (httpx.HTTPError, ProviderUnavailable, ProviderBlocked):
                    continue
                if not phase.stop.is_set():
                    phase.loaded.append(ms)
                    del phase.loaded[:-LOADED_MAX_POINTS]

        workers = [asyncio.create_task(worker(i)) for i in range(STREAMS)]
        helpers = [
            asyncio.create_task(reporter()),
            asyncio.create_task(phase.stop.wait()),
            asyncio.create_task(loaded_prober()),
        ]
        all_workers: asyncio.Future[Any] = asyncio.gather(*workers, return_exceptions=True)
        try:
            await asyncio.wait(
                [all_workers, helpers[1]],
                timeout=self.test_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            phase.stop.set()
            phase.ended_s = phase.clock.elapsed
            await asyncio.wait(workers, timeout=5)
            errors = [
                t.exception() for t in workers if t.done() and not t.cancelled() and t.exception()
            ]
            if errors and phase.total == 0:
                raise errors[0]  # type: ignore[misc]
        finally:
            for task in (*workers, *helpers):
                task.cancel()
            with contextlib.suppress(BaseException):
                await all_workers
        return phase
