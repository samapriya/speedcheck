"""Command line interface. The only module that prints.

Exit codes: 0 all requested providers succeeded; 1 every provider failed;
2 usage error; 3 threshold breached (from 0.3.0); 4 some providers failed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from . import output
from .errors import UnknownProvider
from .models import SpeedResult
from .providers.base import Capability, ProgressEvent, Requirement, RunOptions
from .registry import DEFAULT_PROVIDER, Registry
from .runner import run_many
from .thresholds import Thresholds, evaluate

EXIT_OK, EXIT_ALL_FAILED, EXIT_USAGE, EXIT_THRESHOLD, EXIT_PARTIAL = 0, 1, 2, 3, 4
VERSION_CHECK_TIMEOUT_S = 2

log = logging.getLogger("speedcheck")


# --- update check --------------------------------------------------------------


def _version_tuple(text: str) -> tuple[int, ...]:
    parts = []
    for piece in text.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def compare_versions(version1: str, version2: str) -> int:
    """Return 1 if version1 > version2, -1 if lower, 0 if equal."""
    v1, v2 = _version_tuple(version1), _version_tuple(version2)
    width = max(len(v1), len(v2))
    v1 += (0,) * (width - len(v1))
    v2 += (0,) * (width - len(v2))
    return (v1 > v2) - (v1 < v2)


def installed_version() -> str | None:
    try:
        return version("speedcheck")
    except PackageNotFoundError:
        return None


def latest_version() -> str | None:
    """Latest version on PyPI, or None on any error (offline, slow, bad JSON)."""
    try:
        import httpx

        response = httpx.get(
            "https://pypi.org/pypi/speedcheck/json", timeout=VERSION_CHECK_TIMEOUT_S
        )
        response.raise_for_status()
        return str(response.json()["info"]["version"])
    except Exception:
        return None


UPDATE_CHECK_EVERY_S = 24 * 3600


def cached_latest_version() -> str | None:
    """PyPI's latest version, asking PyPI at most once a day (cached on disk)."""
    import time

    from .history import data_dir

    cache = data_dir() / "update-check.json"
    try:
        data = json.loads(cache.read_text())
        if time.time() - float(data["checked_at"]) < UPDATE_CHECK_EVERY_S:
            return data.get("latest")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    latest = latest_version()
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"checked_at": time.time(), "latest": latest}))
    except OSError:
        pass
    return latest


def update_notice() -> str | None:
    """A one-line upgrade notice, or None. Never raises."""
    if os.environ.get("SPEEDCHECK_NO_UPDATE_CHECK"):
        return None
    current, latest = installed_version(), cached_latest_version()
    if current and latest and compare_versions(latest, current) == 1:
        return f"speedcheck {latest} is available (you have {current}): pip install -U speedcheck"
    return None


# --- commands --------------------------------------------------------------------


def _progress_printer(enabled: bool) -> Callable[[ProgressEvent], None]:
    last: dict[str, str] = {}

    def emit(event: ProgressEvent) -> None:
        if not enabled:
            return
        speed = f" {event.mbps:,.1f} Mbps" if event.mbps is not None else ""
        line = f"  {event.provider}: {event.phase}{speed}"
        if last.get("line") != line:
            last["line"] = line
            sys.stderr.write("\r\x1b[2K" + line)
            sys.stderr.flush()
            if event.phase == "done":
                sys.stderr.write("\n")

    return emit


def exit_code(results: Sequence[SpeedResult]) -> int:
    if not results:
        return EXIT_USAGE
    failed = sum(r.status == "error" for r in results)
    if failed == len(results):
        return EXIT_ALL_FAILED
    if failed or any(r.status == "partial" for r in results):
        return EXIT_PARTIAL
    return EXIT_OK


def cmd_run(args: argparse.Namespace, registry: Registry) -> int:
    names: list[str] = list(args.providers)
    if args.type:
        print(
            "Note: `run --type X` is deprecated; use `speedcheck run X`.",
            file=sys.stderr,
        )
        names.append(args.type)
    if args.all:
        names = []
        for name in registry.names():
            cls, availability = registry.describe(name)
            if availability.status != "ok" or cls is None:
                continue
            if args.server:
                # --all --server X: every provider that can test a custom server.
                if Capability.CUSTOM_SERVER in cls.capabilities:
                    names.append(name)
            elif Requirement.SERVER not in cls.requires and not cls.explicit_only:
                names.append(name)
    names = list(dict.fromkeys(names)) or [DEFAULT_PROVIDER]
    for name in names:
        registry.entry(name)  # UnknownProvider -> exit 2

    if args.no_download and args.no_upload:
        print(
            "error: --no-download and --no-upload together leave nothing to measure",
            file=sys.stderr,
        )
        return EXIT_USAGE

    opts = RunOptions(
        download=not args.no_download,
        upload=not args.no_upload,
        timeout_s=args.timeout,
        ip_version=4 if args.ipv4 else 6 if args.ipv6 else None,
        max_data_mb=args.max_data,
        server=args.server,
    )
    if args.server:
        server_caps = {Capability.CUSTOM_SERVER, Capability.SITE_CHOICE}
        unsupported = [
            n
            for n in names
            if not server_caps & set(getattr(registry.describe(n)[0], "capabilities", ()))
        ]
        if unsupported:
            print(
                f"error: --server is not supported by: {', '.join(unsupported)}",
                file=sys.stderr,
            )
            return EXIT_USAGE
    fmt = args.format or "table"
    show_progress = sys.stderr.isatty() and not args.quiet
    gw_addr = gw_ms = None
    if not args.no_gateway:
        # Measured once, on an idle line, before any provider runs.
        from .gateway import gateway_latency

        gw_addr, gw_ms = gateway_latency(count=3)
    # The adapter does not change during a test, so detect it in the background
    # (on Windows this takes a few seconds of PowerShell start-up).
    import concurrent.futures

    from .context import connection_context

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    context_future = None if args.no_context else pool.submit(connection_context)
    # --repeat N: round-robin (a b c a b c ...), so a slow minute on the line
    # does not land on one provider only.
    run_names = [n for _ in range(max(1, args.repeat)) for n in names]
    results = asyncio.run(
        run_many(run_names, opts, _progress_printer(show_progress), registry=registry)
    )
    connection = None
    if context_future is not None:
        try:
            connection = context_future.result(timeout=15)
        except Exception:
            connection = None
    pool.shutdown(wait=False, cancel_futures=True)
    results = [
        r.replace(
            latency_gateway_ms=gw_ms if gw_ms is not None else r.latency_gateway_ms,
            connection=connection or r.connection,
        )
        for r in results
    ]

    past: list[dict[str, Any]] = []
    try:
        from datetime import UTC, datetime, timedelta

        from .history import History

        with History() as store:
            # Read "your normal" before this run is saved, so it is not compared with itself.
            past = [row.result for row in store.rows(since=datetime.now(UTC) - timedelta(days=30))]
            if not args.no_history:
                store.add(results)  # every individual run is kept
    except Exception as exc:  # history must never cost the user their result
        log.warning("could not use history: %s", exc)

    from .aggregate import combine_all

    results = combine_all(results)  # one result per provider (medians when repeated)

    from .diagnose import diagnose
    from .plan import load_plan

    plan = load_plan()
    findings = diagnose(
        results,
        connection=connection,
        gateway_ms=gw_ms,
        plan_down=plan.download_mbps if plan else None,
        history=past,
    )

    if fmt == "json":
        text = output.to_json(results, findings=findings)
    elif fmt == "csv":
        text = output.to_csv(results)
    elif fmt == "prometheus":
        text = output.to_prometheus(results).rstrip("\n")
    elif fmt == "influx":
        text = output.to_influx(results)
    else:
        encoding = "utf-8" if args.output else getattr(sys.stdout, "encoding", None)
        text = output.table(results, ascii_only=not output.can_encode_box_drawing(encoding))
        context_line = output.connection_line(connection, gw_addr, gw_ms)
        if context_line:
            text += "\n" + context_line
        if findings:
            text += "\n\n" + "\n".join(f.render() for f in findings)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)

    notice = update_notice() if not args.quiet else None
    if notice:
        print(notice, file=sys.stderr)
    code = exit_code(results)
    breaches = evaluate(results, _thresholds(args))
    for breach in breaches:
        print(f"threshold breached: {breach.describe()}", file=sys.stderr)
    if breaches and code != EXIT_ALL_FAILED:
        return EXIT_THRESHOLD
    return code


def _thresholds(args: argparse.Namespace) -> Thresholds:
    return Thresholds(
        min_download_mbps=args.min_download,
        min_upload_mbps=args.min_upload,
        max_latency_ms=args.max_latency,
        min_rpm=args.min_rpm,
    )


def cmd_history(args: argparse.Namespace, registry: Registry) -> int:
    from .history import History, parse_since, sparkline

    since = parse_since(args.since) if args.since else None
    with History() as store:
        rows = store.rows(last=args.last, since=since, providers=args.provider or None)
        location = store.path
    if args.format in ("json", "csv"):
        results = [r.result for r in rows]
        if args.format == "json":
            text = json.dumps(results, indent=2)
        else:
            import csv
            import io

            from .output import CSV_FIELDS

            buf = io.StringIO()
            writer = csv.DictWriter(
                buf, fieldnames=CSV_FIELDS, lineterminator="\n", extrasaction="ignore"
            )
            writer.writeheader()
            for d in results:
                row = {k: d.get(k) for k in CSV_FIELDS}
                row["method"] = (d.get("method") or {}).get("name")
                row["server"] = (d.get("server") or {}).get("name")
                err = d.get("error")
                row["error"] = f"{err['code']}: {err['message']}" if err else None
                writer.writerow({k: "" if v is None else v for k, v in row.items()})
            text = buf.getvalue().rstrip("\n")
        if args.output:
            Path(args.output).write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return EXIT_OK

    if not rows:
        print(f"No results yet in {location}. Run `speedcheck run` first.")
        return EXIT_OK
    ascii_only = not output.can_encode_box_drawing(getattr(sys.stdout, "encoding", None))

    def f(v: float | None) -> str:
        return "-" if v is None else f"{v:,.1f}"

    print(
        f"{'When (local time)':<17}  {'Provider':<14} {'Down':>8} {'Up':>7} {'Idle':>6} {'Loaded':>7}  Status"
    )
    for r in rows:
        when = (
            __import__("datetime")
            .datetime.fromisoformat(r.ts_utc.replace("Z", "+00:00"))
            .astimezone()
            .strftime("%Y-%m-%d %H:%M")
        )
        v = r.values
        loaded = [
            x for x in (v["latency_loaded_down_ms"], v["latency_loaded_up_ms"]) if x is not None
        ]
        print(
            f"{when:<17}  {r.provider:<14} {f(v['download_mbps']):>8} {f(v['upload_mbps']):>7} "
            f"{f(v['latency_idle_ms']):>6} {f(max(loaded) if loaded else None):>7}  {r.status}"
        )
    print("\nDownload trend per provider (oldest to newest):")
    by_provider: dict[str, list[float | None]] = {}
    for r in rows:
        if r.status != "error":
            by_provider.setdefault(r.provider, []).append(r.values["download_mbps"])
    for name, values in by_provider.items():
        present = [x for x in values if x is not None]
        if present:
            print(
                f"  {name:<14} {sparkline(values, ascii_only=ascii_only)}  "
                f"{min(present):,.0f}-{max(present):,.0f} Mbps over {len(values)} runs"
            )
    from .plan import delivery, load_plan

    plan = load_plan()
    if plan:
        report = delivery(rows, plan)
        print(f"\nShare of your plan ({plan}) delivered, median of each run's best result:")
        for name, s in report.items():
            down = "-" if s["download_pct"] is None else f"{s['download_pct']:g}%"
            up = "-" if s["upload_pct"] is None else f"{s['upload_pct']:g}%"
            print(f"  {name:<10} down {down:>7}  up {up:>7}  ({s['runs']} runs)")
    else:
        print("\nTip: `speedcheck plan 500/50` records your plan's speeds to see how much you get.")
    print(f"\n{len(rows)} results from {location}")
    return EXIT_OK


def cmd_explain(args: argparse.Namespace, registry: Registry) -> int:
    """Re-read a saved run and print its table, connection and diagnosis. No new test."""
    from datetime import timedelta

    from .aggregate import combine_all
    from .diagnose import diagnose
    from .history import History
    from .models import SpeedResult
    from .plan import load_plan

    with History() as store:
        rows = store.rows(last=2000)
    run_ids = list(dict.fromkeys(row.run_id for row in reversed(rows)))  # newest first
    if not run_ids:
        print("No saved runs yet. Run `speedcheck run` first.")
        return EXIT_OK
    if args.run > len(run_ids):
        print(f"error: only {len(run_ids)} saved runs", file=sys.stderr)
        return EXIT_USAGE
    run_id = run_ids[args.run - 1]
    chosen = [row for row in rows if row.run_id == run_id]
    results = [SpeedResult.from_dict(row.result) for row in chosen]
    started = min(r.timestamp for r in results)
    past = [
        row.result
        for row in rows
        if row.run_id != run_id
        and started - timedelta(days=30) <= SpeedResult.from_dict(row.result).timestamp < started
    ]
    combined = combine_all(results)
    connection = next((r.connection for r in results if r.connection), None)
    gw_ms = next((r.latency_gateway_ms for r in results if r.latency_gateway_ms is not None), None)
    plan = load_plan()
    findings = diagnose(
        combined,
        connection=connection,
        gateway_ms=gw_ms,
        plan_down=plan.download_mbps if plan else None,
        history=past,
    )
    if args.json:
        print(output.to_json(combined, findings=findings, wrap=True))
        return EXIT_OK
    when = started.astimezone().strftime("%Y-%m-%d %H:%M")
    print(f"Run from {when} ({len(results)} results)")
    ascii_only = not output.can_encode_box_drawing(getattr(sys.stdout, "encoding", None))
    print(output.table(combined, ascii_only=ascii_only))
    line = output.connection_line(connection, None, gw_ms)
    if line:
        print(line)
    if findings:
        print()
        print("\n".join(f.render() for f in findings))
    else:
        print("\nNo problems found.")
    return EXIT_OK


def cmd_plan(args: argparse.Namespace, registry: Registry) -> int:
    from .plan import load_plan, parse_plan, save_plan

    if args.speeds:
        try:
            plan = parse_plan(args.speeds)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE
        save_plan(plan)
        print(f"plan saved: {plan}")
        return EXIT_OK
    current = load_plan()
    print(f"plan: {current}" if current else "no plan saved; set one with: speedcheck plan 500/50")
    return EXIT_OK


def cmd_list(args: argparse.Namespace, registry: Registry) -> int:
    rows: list[dict[str, Any]] = []
    for name in registry.names():
        cls, availability = registry.describe(name)
        rows.append(
            {
                "name": name,
                "title": getattr(cls, "title", ""),
                "status": availability.status,
                "reason": availability.reason,
                "method": getattr(getattr(cls, "method", None), "name", None),
                "aggregation": getattr(getattr(cls, "method", None), "aggregation", None),
                "needs": sorted(str(r) for r in getattr(cls, "requires", ())),
                "builtin": registry.entry(name).builtin,
            }
        )
    if getattr(args, "json", False):
        print(json.dumps(rows, indent=2))
        return EXIT_OK
    width = max(len(r["name"]) for r in rows)
    sw = max(len(r["status"]) for r in rows)
    for r in rows:
        needs = f" [needs {', '.join(r['needs'])}]" if r["needs"] else ""
        print(f"{r['name']:<{width}}  {r['status']:<{sw}}  {r['title']}{needs}")
        if r["reason"]:
            print(f"{'':<{width}}  {'':<{sw}}  {r['reason']}")
        if args.methods and r["aggregation"]:
            print(f"{'':<{width}}  {'':<{sw}}  method: {r['method']}: {r['aggregation']}")
    return EXIT_OK


def cmd_info(args: argparse.Namespace, registry: Registry) -> int:
    print("Note: `speedcheck info` is deprecated; use `speedcheck list`.", file=sys.stderr)
    args.methods = False
    return cmd_list(args, registry)


def cmd_monitor(args: argparse.Namespace, registry: Registry) -> int:
    from .history import History
    from .monitor import (
        Monitor,
        MonitorConfig,
        gateway_probe,
        make_internet_probe,
        make_webhook,
        parse_duration,
    )

    try:
        every = parse_duration(args.every)
        probe_every = parse_duration(args.probe_every)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if every < 60:
        print("error: --every must be at least 60s", file=sys.stderr)
        return EXIT_USAGE
    names = list(dict.fromkeys(args.providers)) or [DEFAULT_PROVIDER]
    for name in names:
        registry.entry(name)
    opts = RunOptions(timeout_s=args.timeout, max_data_mb=args.max_data, server=args.server)
    config = MonitorConfig(
        providers=names,
        every_s=every,
        probe_every_s=probe_every,
        opts=opts,
        thresholds=_thresholds(args),
        webhook=args.webhook,
        max_cycles=args.count,
    )

    async def runner(provider_names: Sequence[str], run_opts: RunOptions) -> list[SpeedResult]:
        return await run_many(provider_names, run_opts, registry=registry)

    async def go() -> None:
        probe, close = make_internet_probe()
        try:
            with History() as store:
                print(
                    f"monitoring {', '.join(names)} every {args.every} "
                    f"(probes every {args.probe_every}); history: {store.path}. Ctrl+C stops.",
                    file=sys.stderr,
                )
                await Monitor(
                    config,
                    run_many=runner,
                    history=store,
                    probe_internet=probe,
                    probe_gateway=gateway_probe,
                    notify=make_webhook(args.webhook) if args.webhook else None,
                ).run()
        finally:
            await close()

    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        print("\nmonitor stopped", file=sys.stderr)
    return EXIT_OK


def cmd_serve(args: argparse.Namespace, registry: Registry) -> int:
    from .serve import serve

    print(
        f"serving Prometheus metrics at http://{args.host}:{args.port}/metrics "
        "(latest saved result per provider). Ctrl+C stops.",
        file=sys.stderr,
    )
    try:
        serve(args.host, args.port)
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)
    except OSError as exc:
        print(f"error: cannot listen on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return EXIT_ALL_FAILED
    return EXIT_OK


def cmd_scores(args: argparse.Namespace, registry: Registry) -> int:
    from .scores import config_path, default_toml, load_profiles

    path = config_path()
    if args.edit:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(default_toml(), encoding="utf-8")
            print(f"wrote the default profiles to {path}")
        print(f"edit: {path}")
        return EXIT_OK
    source = str(path) if path.exists() else "built-in defaults"
    print(f"'Good for' profiles ({source}):")
    for p in load_profiles():
        print(
            f"  {p.name:<14} download >= {p.min_download_mbps:g} Mbps, upload >= "
            f"{p.min_upload_mbps:g} Mbps, latency {p.latency_ok_ms:g} ms (100) to "
            f"{p.latency_bad_ms:g} ms (0), loss {p.loss_ok_pct:g}% to {p.loss_bad_pct:g}%"
        )
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace, registry: Registry) -> int:
    from . import doctor

    checks = doctor.run_checks()
    if args.json:
        print(json.dumps(doctor.as_dicts(checks), indent=2))
    else:
        print(doctor.render(checks))
    return EXIT_ALL_FAILED if any(c.status == "fail" for c in checks) else EXIT_OK


def cmd_setup(args: argparse.Namespace, registry: Registry) -> int:
    """Install the one browser speedcheck uses (Chromium)."""
    import importlib.util

    if importlib.util.find_spec("playwright") is None:
        print(
            "The browser-based providers need the optional extra first:\n"
            '  pip install "speedcheck[browser]"\n'
            "then run `speedcheck setup` again.",
            file=sys.stderr,
        )
        return EXIT_ALL_FAILED
    commands = [[sys.executable, "-m", "playwright", "install", "chromium"]]
    if sys.platform.startswith("linux"):
        # System libraries for Chromium; needs root on most distributions.
        commands.append([sys.executable, "-m", "playwright", "install-deps", "chromium"])
    for command in commands:
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            print(
                f"Playwright setup failed ({' '.join(command[2:])}):\n{result.stderr.strip()}",
                file=sys.stderr,
            )
            return EXIT_ALL_FAILED
    print("Successfully set up Playwright. Setup complete")
    return EXIT_OK


# --- parser ------------------------------------------------------------------------


def _add_threshold_args(parser: argparse.ArgumentParser) -> None:
    g = parser.add_argument_group("thresholds (exit code 3 when breached)")
    g.add_argument("--min-download", type=float, metavar="MBPS")
    g.add_argument("--min-upload", type=float, metavar="MBPS")
    g.add_argument("--max-latency", type=float, metavar="MS", help="idle latency")
    g.add_argument("--min-rpm", type=float, metavar="RPM")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speedcheck", description="Simple CLI for running internet speed tests"
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {installed_version() or 'unknown'}"
    )
    parser.add_argument("-v", "--verbose", action="count", default=0, help="-v info, -vv debug")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    run = sub.add_parser("run", help="run one or more speed tests")
    run.add_argument("providers", nargs="*", metavar="PROVIDER", help="default: cloudflare")
    run.add_argument("--all", action="store_true", help="run every available provider")
    run.add_argument("--type", help=argparse.SUPPRESS)  # deprecated 0.0.x spelling
    fmt = run.add_mutually_exclusive_group()
    fmt.add_argument("--json", dest="format", action="store_const", const="json")
    fmt.add_argument("--csv", dest="format", action="store_const", const="csv")
    fmt.add_argument("--table", dest="format", action="store_const", const="table")
    fmt.add_argument(
        "--prometheus",
        dest="format",
        action="store_const",
        const="prometheus",
        help="Prometheus text format (for node_exporter's textfile collector)",
    )
    fmt.add_argument(
        "--influx",
        dest="format",
        action="store_const",
        const="influx",
        help="InfluxDB line protocol",
    )
    run.add_argument("-o", "--output", metavar="FILE", help="write the result to FILE")
    run.add_argument("--no-download", action="store_true")
    run.add_argument("--no-upload", action="store_true")
    ipv = run.add_mutually_exclusive_group()
    ipv.add_argument("-4", "--ipv4", action="store_true")
    ipv.add_argument("-6", "--ipv6", action="store_true")
    run.add_argument(
        "--timeout", type=float, default=60.0, metavar="S", help="per provider (default 60)"
    )
    run.add_argument(
        "--max-data",
        type=float,
        metavar="MB",
        help="stop transfers once about MB megabytes have been used, per provider",
    )
    run.add_argument(
        "--server",
        metavar="URL",
        help="test against your own server (providers that support it, e.g. librespeed)",
    )
    run.add_argument(
        "--no-gateway", action="store_true", help="skip pinging your router before the test"
    )
    run.add_argument(
        "--repeat",
        type=int,
        default=1,
        metavar="N",
        help="run each provider N times and report medians (honest numbers on noisy Wi-Fi)",
    )
    run.add_argument("--no-history", action="store_true", help="do not save this run")
    run.add_argument(
        "--no-context",
        action="store_true",
        help="do not record the network adapter (Wi-Fi, link rate)",
    )
    _add_threshold_args(run)
    run.add_argument("-q", "--quiet", action="store_true", help="no progress or notices")
    run.set_defaults(func=cmd_run)

    mon = sub.add_parser("monitor", help="test on a schedule, probe in between, alert")
    mon.add_argument("providers", nargs="*", metavar="PROVIDER", help="default: cloudflare")
    mon.add_argument(
        "--every", default="30m", help="full test interval, e.g. 30m, 2h (default 30m)"
    )
    mon.add_argument("--probe-every", default="60s", help="light probe interval (default 60s)")
    mon.add_argument(
        "--webhook", metavar="URL", help="POST a JSON alert here on a breach or outage"
    )
    mon.add_argument("--count", type=int, metavar="N", help="stop after N full tests")
    mon.add_argument("--timeout", type=float, default=90.0, metavar="S")
    mon.add_argument("--max-data", type=float, metavar="MB")
    mon.add_argument("--server", metavar="URL")
    _add_threshold_args(mon)
    mon.set_defaults(func=cmd_monitor)

    ex = sub.add_parser("explain", help="diagnose a saved run again, without testing")
    ex.add_argument(
        "--run", type=int, default=1, metavar="N", help="1 = latest (default), 2 = the one before"
    )
    ex.add_argument("--json", action="store_true")
    ex.set_defaults(func=cmd_explain)

    pl = sub.add_parser("plan", help="record your ISP plan's speeds, e.g. 500/50")
    pl.add_argument("speeds", nargs="?", metavar="DOWN/UP", help="in Mbps; omit to show")
    pl.set_defaults(func=cmd_plan)

    srv = sub.add_parser("serve", help="Prometheus /metrics endpoint over saved results")
    srv.add_argument("--host", default="127.0.0.1", help="default 127.0.0.1 (this machine only)")
    srv.add_argument("--port", type=int, default=9283)
    srv.set_defaults(func=cmd_serve)

    sc = sub.add_parser("scores", help="show the 'good for' profiles; --edit to customise")
    sc.add_argument("--edit", action="store_true", help="write the defaults to a file to edit")
    sc.set_defaults(func=cmd_scores)

    hist = sub.add_parser("history", help="show or export saved results")
    hist.add_argument("--last", type=int, default=20, metavar="N", help="default 20")
    hist.add_argument("--since", metavar="WHEN", help="a date, timestamp, or 7d / 12h / 30m")
    hist.add_argument("--provider", action="append", metavar="NAME")
    hfmt = hist.add_mutually_exclusive_group()
    hfmt.add_argument("--json", dest="format", action="store_const", const="json")
    hfmt.add_argument("--csv", dest="format", action="store_const", const="csv")
    hist.add_argument("-o", "--output", metavar="FILE")
    hist.set_defaults(func=cmd_history)

    lst = sub.add_parser("list", help="list providers and their status")
    lst.add_argument("--json", action="store_true")
    lst.add_argument("--methods", action="store_true", help="explain each method")
    lst.set_defaults(func=cmd_list)

    info = sub.add_parser("info", help=argparse.SUPPRESS)
    info.set_defaults(func=cmd_info, json=False)

    doc = sub.add_parser("doctor", help="check connectivity, IPv6, browser and Ookla CLI")
    doc.add_argument("--json", action="store_true")
    doc.set_defaults(func=cmd_doctor)

    setup = sub.add_parser("setup", help="install Chromium for the browser-based providers")
    setup.set_defaults(func=cmd_setup)
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=[logging.WARNING, logging.INFO, logging.DEBUG][min(args.verbose, 2)],
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if not getattr(args, "func", None):
        parser.print_help()
        sys.exit(EXIT_USAGE)
    registry = Registry()
    try:
        code = args.func(args, registry)
    except UnknownProvider as exc:
        print(f"speedcheck: error: {exc}", file=sys.stderr)
        code = EXIT_USAGE
    except KeyboardInterrupt:
        print("\nInterrupted", file=sys.stderr)
        code = 130
    sys.exit(code)


if __name__ == "__main__":
    main()
