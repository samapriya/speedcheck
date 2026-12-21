# Scheduling recipes

`speedcheck monitor` is the simplest way to test on a schedule. If you prefer your system's
scheduler, run `speedcheck run` from it: results still go to history, and the exit code tells
the scheduler whether the line met your thresholds.

## Linux and macOS: cron

```
# every 30 minutes; results saved to history, log of failures
*/30 * * * * speedcheck run -q --min-download 100 >/dev/null 2>>"$HOME/speedcheck.log"
```

## Linux: systemd user service for `monitor`

`~/.config/systemd/user/speedcheck.service`:

```ini
[Unit]
Description=speedcheck monitor
After=network-online.target

[Service]
ExecStart=%h/.local/bin/speedcheck monitor --every 30m --min-download 100 --webhook https://ntfy.sh/my-topic
Restart=on-failure
Environment=SPEEDCHECK_NO_UPDATE_CHECK=1

[Install]
WantedBy=default.target
```

```
systemctl --user enable --now speedcheck
journalctl --user -u speedcheck -f
```

## Windows: Task Scheduler

```
schtasks /Create /TN "speedcheck" /SC MINUTE /MO 30 /TR "speedcheck run -q --no-gateway"
```

Run it from a terminal where `speedcheck` is on PATH. To remove it:
`schtasks /Delete /TN "speedcheck" /F`.

## Exporting for a spreadsheet or Grafana

```
speedcheck history --since 30d --csv -o last-month.csv
```
