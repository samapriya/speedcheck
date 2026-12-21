# Changelog

All notable changes to speedcheck are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[semantic versioning](https://semver.org/).

## [0.1.0] - 2026-12-20

A rebuild of speedcheck around one result format, with more providers and latency measured
while the line is busy.

### Upgrading from 0.0.5
- Python 3.11 or later is required.
- The JSON output has a new format; see `docs/results.md`.
- Fast.com and SpeedSmart need `pip install "speedcheck[browser]"`, then `speedcheck setup`.
- Ookla needs Ookla's official CLI, with its licence accepted by you.
- `run --type X` and `info` still work but print a deprecation notice.

### Added
- One result schema for every provider (`SpeedResult`): numeric fields with units in the key names, `None` for anything not measured, and the measurement method recorded with every number. JSON Schema in `schema/speedresult-1.json`.
- `speedcheck run [PROVIDER ...]` runs several providers one after another and prints a comparison table with the median and spread. `--all` runs every available provider.
- `--json`, `--csv`, `--table` and `-o FILE` output; JSON goes to stdout alone, progress and notices to stderr.
- `--no-download`, `--no-upload`, `-4`/`--ipv4`, `-6`/`--ipv6`, `--timeout` (per provider, default 60 s), `-q`, `-v`.
- `speedcheck list` (with `--json` and `--methods`) shows each provider's status, method and requirements.
- Exit codes: 0 all succeeded, 1 all failed, 2 usage error, 4 some failed.
- Python API: `speedcheck.run("cloudflare")` and `await speedcheck.arun(...)` return a `SpeedResult`.
- Third-party providers can register through the `speedcheck.providers` entry-point group.
- M-Lab results include idle latency (TCP minimum RTT) and the TCP retransmit rate from the server's own measurements.
- New `librespeed` provider: picks the closest public LibreSpeed server, or tests your own instance with `--server URL`. Six download and three upload streams, 15 s per direction, ramp-up discarded.
- `ookla` now runs Ookla's official `speedtest` CLI and reports jitter, loaded latency, packet loss and the result link. Speedcheck never accepts Ookla's licence for you; run `speedtest` once yourself.
- `--max-data MB` stops transfers once roughly that much data has been used (per provider).
- `speedcheck doctor` checks DNS, your router, IPv4 and IPv6 connectivity, the browser extra and Ookla's CLI, and says how to fix each problem.
- Latency under load: Cloudflare and LibreSpeed time requests on a separate connection while transfers run (every 400 ms, last 20 per direction) and report the median per direction, the 95th percentile, and the increase over idle latency.
- New `rpm` provider: responsiveness in round trips per minute, implemented from IETF draft-ietf-ippm-responsiveness-09, classed poor / fair / good / excellent. It needs `--server` pointing at an RPM server; there is no default server.
- New `networkquality` provider on macOS: wraps Apple's built-in `networkQuality -c`.
- Router latency: `run` pings your default gateway once before testing and adds `latency_gateway_ms` to every result (`--no-gateway` skips it). A slow router ping points at Wi-Fi or the local network rather than the ISP.
- The table shows loaded latency and RPM columns, and the method name instead of the long description.
- History: every `run` is saved to a local SQLite file (`--no-history` skips it). `speedcheck history` shows recent results with a trend line per provider, filters by `--since` and `--provider`, and exports `--csv` or `--json`.
- Thresholds: `--min-download`, `--min-upload`, `--max-latency`, `--min-rpm`; a breach exits with code 3. With several providers the median is judged.
- `speedcheck monitor`: a full test every `--every` interval (with up to 10% random offset), light probes to the router and Cloudflare every minute in between, results to history, and alerts on stderr or to a `--webhook` for threshold breaches, total failures and outages (at most once per 15 minutes per rule).
- Documentation site (MkDocs Material) in `docs/`, published to GitHub Pages by `.github/workflows/docs.yml`.
- "Good for" scores for video calls, gaming and 4K streaming (0-100, IETF Quality of Outcome method), shown under the table and in multi-provider JSON; `speedcheck scores --edit` writes the profiles to a file to customise.
- `speedcheck plan 500/50` records your plan; `history` then shows the share of it delivered, overall and by time of day.
- `--prometheus` and `--influx` output, and `speedcheck serve`, a Prometheus `/metrics` endpoint over saved results.
- A Dockerfile (core providers, history in a `/data` volume); CI builds it and starts it without network.
- Connection context on every result (`connection`): Wi-Fi, Ethernet, cellular or VPN, adapter, link rate, and on Wi-Fi the standard, band, channel and signal where the OS allows. The Wi-Fi network name is never recorded. `--no-context` skips it.
- A plain-language diagnosis under the table and in multi-provider JSON: Wi-Fi bottleneck, weak signal, slow router, bufferbloat, share of your plan, providers that disagree, VPN, high idle latency, packet loss, and comparison with your own recent results at the same time of day.
- `speedcheck doctor` finds Ookla's CLI the same way the provider does and warns when the old Python `speedtest-cli` is first on PATH.
- `--repeat N` runs each provider N times, round-robin, and reports medians with the range; history keeps every run.
- New `datacenter` provider: download speed to a chosen region from the test files Vultr (25 sites) and OVH (2) publish. `--server europe`, `--server de`, `--server tokyo`, a site key, or any large file URL; the nearest matching site is used.
- New `libreqos` provider: wraps LibreQoS's `libreqos-test` client (Linux, or WSL on Windows), always with `--no-submit`. Adds LibreQoS's grade, its bloat figures and a both-directions-at-once phase. Run by name; `run --all` leaves it out because it takes about 1.5 minutes and cannot cap its data use. `speedcheck doctor` checks for the client.
- Providers can declare a minimum timeout (`min_timeout_s`) for tests that cannot finish sooner.
- A "capacity" row and `summary.capacity`: the best per-provider median, the headline for what the line can carry.
- `speedcheck explain [--run N] [--json]` diagnoses a saved run again without testing.
- `SpeedResult.from_dict()` rebuilds a result from its JSON, including nested objects.

### Changed
- Cloudflare follows Cloudflare's published method: ramped block sizes, requests under 10 ms excluded, ramp stops once a set takes 1 s, 90th percentile. A size Cloudflare refuses, a stalled transfer, or using 75% of `--timeout` ends the ramp and reports what was measured instead of failing the test.
- Cloudflare latency is the median instead of the mean.
- M-Lab uses `wss://`, falls back through the located servers, and scales upload message size as the ndt7 spec requires (faster links were under-measured).
- Unknown providers are rejected, and failures exit with a non-zero code.
- The update check asks PyPI at most once a day, never at import, with a 2 second timeout. `SPEEDCHECK_NO_UPDATE_CHECK=1` turns it off.
- `speedcheck setup` installs only Chromium, and only runs `install-deps` on Linux.
- Playwright is no longer installed by default; the browser-based providers say so if it is missing.
- OpenSpeedTest is marked known broken: the site blocks automated browsers.
- `httpx` replaces `requests`, and `rich` renders tables.
- Packaging moved to `pyproject.toml` with a `src/` layout. CI tests Linux, macOS and Windows on Python 3.11 to 3.14, and tagged releases go to PyPI through Trusted Publishing.
- The changelog moved from the README into this file.

### Fixed
- `python -m speedcheck`, which failed on a missing import.
- The Cloudflare test no longer depends on the retired `/meta` endpoint, no longer sends your IP to a third-party geo-IP service, and reads multi-entry `Server-Timing` headers correctly (upload speeds were wrong).
- The M-Lab download result was labelled as upload.
- Fast.com runs time out instead of waiting forever.
- Importing speedcheck no longer changes your working directory.
- speedcheck no longer crashes when it is offline.
- Table output falls back to ASCII borders when the output encoding cannot show box-drawing characters.

### Removed
- The `speedtest-cli` dependency: it is unmaintained, and its `speedtest` command hides Ookla's official one.
- The unused `deepdiff` dependency, and `setup.py`.

## [0.0.5]
- Added `speedcheck setup` to handle Playwright and its dependencies.

## [0.0.4]
- Updated the Cloudflare runner to handle an IP address with no region metadata.
- Added an IP-to-region lookup service.

## [0.0.3]
- Avoid printing extraneous information for Cloudflare tests.
- Added dependency information and a blog link.
- Updated the README with a logo and badges.
- Enabled the version check.

## [0.0.2]
- Added SpeedSmart and OpenSpeedTest.
- Increased project maturity to beta.
- Added README docs.
