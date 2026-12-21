# speedcheck

**One command for every major internet speed test, with the method behind every number.**

Different speed tests give different answers on the same line, sometimes by a factor of two.
speedcheck runs them side by side, records how each number was measured, and adds the
measurements that explain a laggy video call: latency while the line is busy, responsiveness
(RPM), and latency to your own router.

Example output:

```
$ speedcheck run cloudflare mlab librespeed fast
┌────────────┬─────────────────────┬─────────┬───────┬──────┬────────┬────────┬─────┬────────┐
│            │                     │    Down │    Up │ Idle │ Jitter │ Loaded │     │        │
│ Provider   │ Method              │    Mbps │  Mbps │   ms │     ms │     ms │ RPM │ Status │
├────────────┼─────────────────────┼─────────┼───────┼──────┼────────┼────────┼─────┼────────┤
│ cloudflare │ cloudflare-blocks/1 │   240.0 │  38.0 │ 20.0 │    2.0 │   45.0 │   - │ ok     │
│ mlab       │ ndt7/0.11           │   290.0 │  40.0 │ 18.0 │      - │      - │   - │ ok     │
│ librespeed │ librespeed-http/1   │   310.0 │  42.0 │ 24.0 │    1.5 │   60.0 │   - │ ok     │
│ fast       │ fast-browser/0      │   300.0 │  41.0 │ 22.0 │      - │   55.0 │   - │ ok     │
├────────────┼─────────────────────┼─────────┼───────┼──────┼────────┼────────┼─────┼────────┤
│ median     │                     │   295.0 │  40.5 │ 21.0 │        │        │     │        │
│ spread     │ min to max          │ 240-310 │ 38-42 │      │        │        │     │        │
└────────────┴─────────────────────┴─────────┴───────┴──────┴────────┴────────┴─────┴────────┘
Loaded = latency while the line is busy (worse direction). Why numbers differ: speedcheck list --methods
gateway (your router): 2 ms
```

## Quick start

```
pip install speedcheck
speedcheck run                 # Cloudflare, the default
speedcheck run --all           # every available provider, with median and spread
speedcheck doctor              # check your setup and connection
```

## What you get

- **Every major test** behind one interface: Cloudflare, M-Lab, LibreSpeed, Ookla (official CLI),
  LibreQoS, Fast.com, SpeedSmart, Apple's networkQuality on macOS, an IETF RPM test, and
  download speed to a datacenter region you choose.
- **One result format**: numbers with units in the field names, `None` when not measured,
  and the method recorded with every result. [Result format](results.md).
- **Latency under load** and **responsiveness (RPM)**, the measurements that track how a
  connection feels, not only how fast it downloads. [Why numbers differ](methodology.md).
- **A plain-language diagnosis** of what is most likely limiting the line, with the evidence.
- **History and monitoring**: every run is saved locally; `speedcheck monitor` tests on a
  schedule, probes in between and can alert a webhook. [Usage](usage.md).
- **Scriptable**: JSON or CSV output, exit codes, thresholds, and a Python API.
- **Private by default**: your IP goes only to the service being tested. No telemetry.
