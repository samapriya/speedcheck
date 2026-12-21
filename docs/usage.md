# Usage

## Run tests

```
speedcheck run [PROVIDER ...] [--all] [--json | --csv | --table] [-o FILE]
               [--no-download | --no-upload] [-4 | -6] [--timeout S] [--max-data MB]
               [--server URL] [--no-gateway] [--no-history] [-q]
               [--min-download MBPS] [--min-upload MBPS] [--max-latency MS] [--min-rpm RPM]
```

| Example | What it does |
| --- | --- |
| `speedcheck run` | Cloudflare (the default) |
| `speedcheck run cloudflare mlab` | Two providers, one after the other, with median and spread |
| `speedcheck run --all` | Every available provider that needs no extra setup or server |
| `speedcheck run --json` | One JSON document on stdout; progress goes to stderr |
| `speedcheck run --csv -o today.csv` | CSV to a file |
| `speedcheck run librespeed --server https://speed.lan/` | Test your own LibreSpeed server (LAN, VPN) |
| `speedcheck run datacenter --server europe` | Download speed to the nearest European datacenter |
| `speedcheck run libreqos` | LibreQoS bufferbloat test, including both directions at once (about 1.5 min) |
| `speedcheck run rpm --server nq.example.net` | Responsiveness against an RPM server |
| `speedcheck run --max-data 200` | Stop each provider after about 200 MB, for metered links |

Providers always run one after another. Running them at the same time would share the
bottleneck and corrupt every number.

## Providers

```
speedcheck list            # status of each provider
speedcheck list --methods  # how each one measures
```

| Name | Needs | Notes |
| --- | --- | --- |
| `cloudflare` | nothing | Default. Cloudflare's published method, single connection |
| `mlab` | nothing | M-Lab NDT7, single TCP stream; adds TCP retransmit rate |
| `librespeed` | nothing | Nearest public LibreSpeed server, or yours with `--server` |
| `datacenter` | nothing | Download speed to a chosen region from Vultr and OVH test files; see below |
| `rpm` | `--server` | IETF responsiveness test; there is no default server |
| `ookla` | Ookla's CLI | Adds packet loss and a result link |
| `libreqos` | LibreQoS's CLI (Linux, or WSL on Windows) | Bufferbloat grade, both directions loaded at once; run by name only, see below |
| `networkquality` | macOS | Apple's built-in tool |
| `fast`, `speedsmart` | browser extra | Drive the real web page |
| `openspeedtest` | | Known broken: the site blocks automated browsers |

## Speed to another region

Speed tests pick a nearby server, so they say little about the route to a game server in
Frankfurt or a colleague in Tokyo. The `datacenter` provider downloads the test files hosting
companies publish at each site. `--server` chooses where:

| `--server` | Sites tried (the one with the lowest ping is used) |
| --- | --- |
| *(none)* | All of them: the nearest one |
| `europe`, `asia`, `north-america`, `south-america`, `oceania`, `africa` | That region |
| `de`, `jp`, `us`, ... | That country |
| `tokyo`, `new-jersey`, ... | That city |
| `vultr-frankfurt`, `ovh-roubaix`, ... | That one site |
| `tokyo,singapore` | Any of the listed |
| `https://...` | Any large file (at least 10 MB) you name |

It measures download speed, idle latency and latency under load; the sites accept no uploads.
Each run downloads for 10 s, so it uses about 1.25 MB per Mbps of speed (about 600 MB at
500 Mbps); `--max-data` caps it.

## LibreQoS bufferbloat test

`speedcheck run libreqos` wraps LibreQoS's own test client. It measures idle latency, then
download, upload and **both directions at once** — the case a video call meets when someone
else is uploading — and reports LibreQoS's A+ to F grade with the usual fields.

- Install the client once: on Linux `curl -fsSL https://download.libreqos.com/cli/install.sh | sh`;
  on Windows run the same command inside WSL (`wsl`). `speedcheck doctor` shows whether it is found.
- speedcheck always passes `--no-submit`, so results are not sent to LibreQoS's public rankings.
- A run takes 60 to 100 s and uses as much data as the line carries, about 1.9 GB at
  500 Mbps. It cannot be capped, so `--max-data` is refused and `run --all` leaves it out.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Every requested provider succeeded and no threshold was breached |
| 1 | Every provider failed |
| 2 | Usage error (unknown provider, bad option) |
| 3 | A threshold was breached |
| 4 | Some providers failed or returned partial results |

## Thresholds

```
speedcheck run --min-download 100 --max-latency 40 -q --json
```

With several providers, download, upload and latency are judged on the **median** of the
successful results, so one outlier does not trip the check. `--min-rpm` uses the lowest RPM.

## History

Every run is saved unless you pass `--no-history`.

```
speedcheck history                    # last 20 results, with a trend line per provider
speedcheck history --since 7d         # 7d, 12h, 30m, or a date
speedcheck history --provider mlab --csv -o mlab.csv
speedcheck history --json --last 100
```

## Monitor

```
speedcheck monitor --every 30m --min-download 100 --webhook https://ntfy.sh/my-topic
```

- A full test every interval (default 30 minutes), offset by up to 10% at random.
- Between tests, a light probe every 60 s to your router and to Cloudflare: about 1 kB each.
- Alerts on stderr and, with `--webhook`, as a JSON POST: on a threshold breach, when every
  provider fails, and after five lost probes in a row ("outage", then "recovered"). Each rule
  alerts at most once per 15 minutes. The JSON includes `text` and `content` fields, so Slack
  and Discord webhooks show the message as is.
- `--count N` stops after N full tests. Ctrl+C stops it at any time.

## Repeats and line capacity

```
speedcheck run cloudflare mlab --repeat 3   # each provider 3 times, round-robin; medians shown
```

Single-connection tests vary a lot between runs on Wi-Fi, so repeating and taking the median gives an honest
number. The line under the table shows each provider's range; history keeps every
individual run.

The **capacity** row is the best per-provider median: any provider that sustains a speed shows
the line can carry it, while slower ones are usually limited by a distant server or a
single connection. It is in the JSON summary as `summary.capacity`.

## Explain a saved run

```
speedcheck explain            # the latest run, diagnosed again, no new test
speedcheck explain --run 2    # the run before
speedcheck explain --json
```

## Connection and diagnosis

Under the table, `run` describes the local link and says what is most likely limiting the
connection, with the evidence and what to try:

```
Connection: Wi-Fi (link 866.7 Mbps); router 192.168.1.1: 18 ms

Warning: Bufferbloat while downloading. Latency rises by 80 ms when the line is busy ...
Warning: Wi-Fi is likely the bottleneck. Your Wi-Fi link runs at 866.7 Mbps, which usually
carries about 563 Mbps of real traffic; the best test reached 450 Mbps. ...
Note: Wi-Fi adds latency before your traffic reaches the internet. ...
```

The checks cover Wi-Fi link rate and signal, router latency, bufferbloat, your plan
(`speedcheck plan`), providers that disagree, VPNs, idle latency, packet loss, and how this
run compares with the same provider at the same time of day over the last 30 days. Multi-provider
JSON includes them under `diagnosis`; every result includes `connection`.

The network adapter is detected in the background while the tests run. On Windows 11, Wi-Fi
signal, band and standard need Location permission (Settings > Privacy & security > Location);
without it the adapter type and link rate are still recorded. The Wi-Fi network name is never
recorded. `--no-context` skips the detection.

## "Good for" scores

Under the table, speedcheck rates the line for video calls, gaming and 4K streaming from 0 to
100, using the IETF Quality of Outcome method: each requirement scores 100 at its "optimal"
point and 0 at its "unacceptable" point, linearly in between, a missed minimum speed scores 0,
and the lowest part is the score. Latency is judged under load (the worse direction's median)
when a provider measured it, otherwise at idle.

```
speedcheck scores           # show the profiles in use
speedcheck scores --edit    # write them to scores.toml in the data folder to customise
```

The default profiles are starting points, not standards.

## Your ISP plan

```
speedcheck plan 500/50      # your plan's download/upload in Mbps
speedcheck history          # now ends with the share of your plan delivered, by time of day
```

Each run counts once, using its best download, and runs are grouped into night, morning,
afternoon and evening (local time). Evenings are when shared networks are busiest.

## Prometheus, InfluxDB and Grafana

```
speedcheck run --prometheus          # text format, e.g. for node_exporter's textfile collector
speedcheck run --influx              # InfluxDB line protocol
speedcheck serve                     # http://127.0.0.1:9283/metrics, latest saved result per provider
```

`serve` reads the history, so run it alongside `speedcheck monitor`. It listens only on this
machine unless you pass `--host 0.0.0.0`.

## Docker

```
docker build -t speedcheck .
docker run --rm speedcheck run --json
docker run -d -v speedcheck-data:/data speedcheck monitor --every 30m
docker run -d -p 9283:9283 -v speedcheck-data:/data speedcheck serve --host 0.0.0.0
```

The image has the core providers only (no browser). History is kept in the `/data` volume.

## Router latency

Before testing, `run` pings your default gateway (your router) three times and adds
`latency_gateway_ms` to every result. Under 2 ms is typical over a cable; 10 ms or more
usually means Wi-Fi. If the router is slow, the problem is local; if the router is fast and
the internet is slow, look at the ISP. Skip it with `--no-gateway`.
