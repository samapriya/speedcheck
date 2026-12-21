# Install

speedcheck needs Python 3.11 or later and runs on Windows, macOS and Linux.

```
pip install speedcheck
```

That is enough for Cloudflare, M-Lab, LibreSpeed, datacenter downloads and the RPM test. No browser is downloaded.

## Optional parts

| You want | Do this |
| --- | --- |
| Fast.com and SpeedSmart (they drive a real browser) | `pip install "speedcheck[browser]"`, then `speedcheck setup` to download Chromium |
| Ookla Speedtest | Install Ookla's official CLI, then run `speedtest` once and type `YES` to accept Ookla's licence. Windows: `winget install Ookla.Speedtest.CLI`. macOS: `brew install teamookla/speedtest/speedtest`. Linux: see [speedtest.net/apps/cli](https://www.speedtest.net/apps/cli) |
| LibreQoS bufferbloat test | Install LibreQoS's client on Linux, or inside WSL on Windows: see [Usage](usage.md#libreqos-bufferbloat-test) |
| Apple networkQuality | Nothing: built into macOS 12 and later |

!!! note "Ookla's licence"
    speedcheck never accepts Ookla's licence for you. Ookla's terms allow personal,
    non-commercial use; read them when the CLI shows them.

!!! warning "The old `speedtest-cli` package"
    The unmaintained Python `speedtest-cli` package installs a command also called
    `speedtest`, which can hide Ookla's real one. speedcheck ignores it; `speedcheck doctor`
    tells you if it is in the way.

## Check your setup

```
speedcheck doctor
```

`doctor` checks DNS, your router, IPv4 and IPv6, the browser extra, and Ookla's and
LibreQoS's clients, and prints a fix for each problem it finds.

## Where data is kept

Results history and a small update-check cache live in your user data folder
(`%LOCALAPPDATA%\speedcheck` on Windows, `~/Library/Application Support/speedcheck` on macOS,
`~/.local/share/speedcheck` on Linux). Set `SPEEDCHECK_DATA_DIR` to use another folder.
Set `SPEEDCHECK_NO_UPDATE_CHECK=1` to turn off the once-a-day check for a newer release.
