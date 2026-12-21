<p align="center">
  <img src="https://github.com/samapriya/speedcheck/assets/6677629/f5eab7b1-ee73-4074-b1fa-662b8bc42752" width="128" height="128" alt="SpeedCheck logo">
</p>

<p align="center">
  <strong>
    SpeedCheck: A Simple combined Internet Speedtest
    <a href="https://pypi.org/project/speedcheck"></a>
  </strong>
</p>

<p align="center">
  <a href="https://github.com/samapriya/speedcheck/actions/workflows/CI.yml"><img
    src="https://github.com/samapriya/speedcheck/actions/workflows/CI.yml/badge.svg"
    alt="Build"
  /></a>
  <a href="https://pypi.org/project/speedcheck"><img
    src="https://img.shields.io/pypi/v/speedcheck"
    alt="Python Package Index"
  /></a>
  <a href="https://opensource.org/licenses/Apache-2.0"><img
    src="https://img.shields.io/badge/License-Apache%202.0-blue.svg"
    alt="License"
  /></a>
</p>

<p align="center">
  One command for every major internet speed test, with the method behind every number.
</p>

Different speed tests give different answers on the same line, sometimes by a factor of two. **SpeedCheck** runs Cloudflare, M-Lab, LibreSpeed, Ookla, LibreQoS, datacenter test files, Fast.com, SpeedSmart and an IETF responsiveness (RPM) test side by side, records how each number was measured, and adds the measurements that explain a laggy video call: latency while the line is busy, responsiveness, and latency to your own router. Read about the [motivation for this project](https://datacommons.substack.com/p/data-commons-and-connectivity-exploring).

## Install

```
pip install speedcheck
```

Python 3.11 or later, on Windows, macOS or Linux. Optional parts:

- Fast.com and SpeedSmart drive a real browser: `pip install "speedcheck[browser]"`, then `speedcheck setup`.
- LibreQoS needs its own client, on Linux or inside WSL on Windows.
- Ookla needs Ookla's official CLI. Install it, then run `speedtest` once to accept Ookla's licence yourself.

## Use

```
speedcheck run                          # Cloudflare, the default
speedcheck run cloudflare mlab librespeed
speedcheck run --all                    # every available provider, with median and spread
speedcheck run --json                   # one JSON document; also --csv, -o FILE
speedcheck run --min-download 100       # exit code 3 if the line falls short
speedcheck list --methods               # providers, status, and how each one measures
speedcheck run datacenter --server europe   # download speed to a region
speedcheck explain                      # what is limiting the line, from the last run
speedcheck history --since 7d           # saved results with trend lines
speedcheck monitor --every 30m --webhook https://ntfy.sh/my-topic
speedcheck doctor                       # check your setup and connection
```

```python
import speedcheck

result = speedcheck.run("mlab")
print(result.download_mbps, result.latency_idle_ms)
```

## Upgrading from 0.0.x

- Python 3.11 or later is required.
- Fast.com and SpeedSmart now need the `browser` extra.
- Ookla now uses Ookla's official CLI instead of `speedtest-cli`.
- The JSON output has a new format: numbers with units in the field names. See the result format below.

`speedcheck run --type X` and `speedcheck info` from 0.0.x still work, with a deprecation notice.

## Documentation

- [Usage](https://github.com/samapriya/speedcheck/blob/main/docs/usage.md): every command, exit codes, thresholds, history and monitor
- [Why the numbers differ](https://github.com/samapriya/speedcheck/blob/main/docs/methodology.md): how each provider measures
- [Result format](https://github.com/samapriya/speedcheck/blob/main/docs/results.md): the JSON fields and error codes
- [Python API](https://github.com/samapriya/speedcheck/blob/main/docs/library.md) and [scheduling recipes](https://github.com/samapriya/speedcheck/blob/main/docs/recipes.md)
- [Write a provider](https://github.com/samapriya/speedcheck/blob/main/docs/providers.md)

## Privacy

Your IP address goes only to the service being tested. There is no telemetry. Results history stays on your machine. speedcheck asks PyPI for a newer version at most once a day; set `SPEEDCHECK_NO_UPDATE_CHECK=1` to turn that off. `doctor` and `monitor` also contact Cloudflare to check that your connection is up.

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](https://github.com/samapriya/speedcheck/blob/main/CONTRIBUTING.md) for the development setup.

## Changelog

See [CHANGELOG.md](https://github.com/samapriya/speedcheck/blob/main/CHANGELOG.md).
