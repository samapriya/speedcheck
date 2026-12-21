# Why the numbers differ

On one line, at one moment, the providers can disagree by a factor of two. That is not a bug in
any of them: they measure different things. speedcheck records the method with every result
(`method` in the JSON, the Method column in the table) so the differences can be read, not
just seen.

## Throughput

| Provider | Connections | Aggregation | What that favours |
| --- | --- | --- | --- |
| Cloudflare | 1 at a time | 90th percentile of requests of 100 kB to 50 MB, ignoring requests under 10 ms | "What you can reliably expect for transfers of these sizes"; drops sharply on a line with stalls |
| M-Lab NDT7 | 1 TCP stream | Mean over 10 s | Single-flow performance; lower than multi-stream on fast or lossy links |
| LibreSpeed | 6 down, 3 up | Bytes after ramp-up (1.5 s down, 3 s up) over 15 s | Close to the line's capacity; depends on the chosen server's distance |
| Datacenter files | 4 | Bytes after 1.5 s ramp-up over 10 s | Capacity to the chosen region; falls with distance |
| Ookla | Several | Ookla's own | Close to capacity on a nearby server |
| LibreQoS | Several, chosen after a warm-up | LibreQoS's own, per phase | Close to capacity; adds a both-directions phase |
| Fast.com | Several | Fast.com page result | Netflix's own servers, usually close to capacity |
| RPM test | Up to 16, both directions at once | Goodput when stable | Saturation, not a speed figure |

Two habits help when comparing:

- **Look at the median and the spread**, which the table prints, not one provider.
- **Repeat.** Single-connection tests (Cloudflare, M-Lab) vary most between runs on Wi-Fi.
  `speedcheck run --repeat 3` does this for you.

## Idle latency and jitter

| Provider | Idle latency is | Jitter is |
| --- | --- | --- |
| Cloudflare | Median time to first byte of 20 empty requests, minus the server's own time | Mean absolute difference between consecutive samples |
| M-Lab | The kernel's minimum TCP round-trip time (`TCPInfo.MinRTT`) | Not reported |
| LibreSpeed | Median of 10 HTTP pings | Mean absolute difference between consecutive samples |
| Datacenter files | Median of 10 one-byte ranged requests | Mean absolute difference between consecutive samples |
| Ookla | Ookla's own | Ookla's own |
| LibreQoS | Median of the idle-phase probes | Mean absolute difference between consecutive idle probes |

M-Lab's figure is a minimum, so it is usually the lowest.

## Latency under load ("Loaded")

A connection can download quickly and still make video calls stutter, because full buffers
somewhere on the path delay everything else ("bufferbloat"). speedcheck measures latency while
the line is busy:

- **Cloudflare, LibreSpeed and datacenter files**: an empty (or one-byte) request every 400 ms on a separate connection, during
  transfers of at least 250 ms; the latest 20 per direction are kept (Cloudflare's own rules).
- **Ookla**: Ookla's interquartile mean of loaded latency.
- **LibreQoS**: the median of LibreQoS's own probes in each loaded phase. Its grade and the
  `raw.bloat_ms` figures use LibreQoS's definition: 90th percentile loaded minus 5th
  percentile idle. `raw.bidirectional` holds the both-directions phase.

The table shows the median of the worse direction. The JSON also has the 95th percentile and
two "increase over idle" figures in `raw.loaded_latency_increase_ms`, because tools disagree on
which to show: the median increase is the gentler one, the 95th percentile increase the one
that matches what you feel during a call.

## Responsiveness (RPM)

The `rpm` provider implements the IETF draft
[*Responsiveness under Working Conditions*](https://datatracker.ietf.org/doc/draft-ietf-ippm-responsiveness/)
(version 09): it fills the line in both directions with HTTP/2 connections and counts how many
round trips per minute still get through, combining new connections (TCP, TLS and HTTP
set-up) and requests queued behind the load.

| RPM | Round trip | Class |
| --- | --- | --- |
| up to 300 | 200 ms or more | poor |
| up to 1,000 | 60 ms or more | fair |
| up to 6,000 | 10 ms or more | good |
| above 6,000 | under 10 ms | excellent |

Differences from the draft's defaults, recorded in `raw.parameters`: 1-second intervals instead
of 5, at most 10 probe pairs per second instead of 100, and the config's `test_endpoint` is
ignored. The test needs an RPM server (`--server`); there is no default.

## Packet loss

Only providers that can see real packet loss report `packet_loss_pct` (Ookla). M-Lab reports
`tcp_retransmit_pct` instead: retransmitted bytes as a share of bytes sent. It rises with loss
but is not the same thing, so the two are never mixed.

## When providers change

Speed-test services change their APIs without notice. A nightly CI job runs
Cloudflare and M-Lab against the real services and opens an issue when one stops working.
