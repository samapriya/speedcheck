"""`speedcheck doctor`, the browser extra, and the --server / --max-data flags."""

from __future__ import annotations

import json
import socket
import subprocess
import types

import pytest

from speedcheck import cli, doctor
from speedcheck.providers import legacy


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Speedtest by Ookla 1.2.0.84 (ea6b6773cf) Windows", "ookla"),
        ("speedtest-cli 2.1.3\nPython 3.12.6", "python"),
        ("something else", "unknown"),
    ],
)
def test_classify_speedtest_binary(text, kind):
    assert doctor.classify_speedtest_binary(text) == kind


def _fake_run(stdout, returncode=0):
    return lambda *a, **k: types.SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)


def test_check_ookla_variants(monkeypatch):
    official = "C:/Users/x/AppData/Local/Microsoft/WinGet/Links/speedtest.exe"

    def setup(found, on_path, version):
        monkeypatch.setattr("speedcheck.providers.ookla.find_binary", lambda: found)
        monkeypatch.setattr(doctor.shutil, "which", lambda name: on_path)
        monkeypatch.setattr(doctor.subprocess, "run", _fake_run(version))

    setup(None, None, "")
    assert doctor.check_ookla().status == "skip"

    # Ookla installed and first on PATH.
    setup(official, official, "Speedtest by Ookla 1.2.0.84")
    assert doctor.check_ookla().status == "pass"

    # Ookla installed (found in the WinGet folder) but the old Python tool is first
    # on PATH. Ookla is found; the shadow is flagged
    # with how to accept the licence by full path.
    setup(official, "C:/Python312/Scripts/speedtest.exe", "speedtest-cli 2.1.3")
    shadowed = doctor.check_ookla()
    assert shadowed.status == "warn"
    assert official in shadowed.detail and "Python speedtest-cli" in shadowed.detail
    assert official in shadowed.fix

    # Only the Python tool: not installed, with the shadow explained.
    setup(None, "C:/Python312/Scripts/speedtest.exe", "speedtest-cli 2.1.3")
    only_python = doctor.check_ookla()
    assert only_python.status == "warn" and "not found" in only_python.detail

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("speedtest", 10)

    monkeypatch.setattr(doctor.subprocess, "run", boom)
    assert doctor._speedtest_kind("/usr/bin/speedtest") == "unknown"


def test_check_browser_variants(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: None)
    assert doctor.check_browser().status == "skip"
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: object())
    exe = tmp_path / "chrome.exe"
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run(str(exe)))
    assert doctor.check_browser().status == "fail"  # path does not exist yet
    exe.write_text("")
    assert doctor.check_browser().status == "pass"
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run("", returncode=1))
    assert doctor.check_browser().status == "fail"


def test_check_dns_and_https(monkeypatch):
    def no_dns(*a, **k):
        raise socket.gaierror("no name")

    monkeypatch.setattr(doctor.socket, "getaddrinfo", no_dns)
    assert doctor.check_dns().status == "fail"
    monkeypatch.setattr(
        doctor.socket,
        "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, 0, 0, "", ("192.0.2.1", 443))],
    )
    assert "IPv4" in doctor.check_dns().detail

    async def ok(url, local):
        return 200, 0.05

    async def refused(url, local):
        raise OSError("unreachable")

    async def forbidden(url, local):
        return 403, 0.05

    monkeypatch.setattr(doctor, "_fetch", ok)
    assert doctor.check_https(4).status == "pass"
    monkeypatch.setattr(doctor, "_fetch", refused)
    assert doctor.check_https(4).status == "fail"
    assert doctor.check_https(6).status == "warn"
    monkeypatch.setattr(doctor, "_fetch", forbidden)
    assert doctor.check_https(4).status == "fail"


def test_run_checks_skips_ipv6_without_ipv4_and_renders(monkeypatch):
    fail = doctor.Check("ipv4", "fail", "down", "fix it")
    monkeypatch.setattr(doctor, "check_dns", lambda: doctor.Check("dns", "pass", "ok"))
    monkeypatch.setattr(doctor, "check_gateway", lambda: doctor.Check("gateway", "pass", "ok"))
    monkeypatch.setattr(doctor, "check_https", lambda family: fail)
    monkeypatch.setattr(doctor, "check_browser", lambda: doctor.Check("browser", "skip", "no"))
    monkeypatch.setattr(doctor, "check_ookla", lambda: doctor.Check("ookla", "skip", "no"))
    monkeypatch.setattr(doctor, "check_libreqos", lambda: doctor.Check("libreqos", "skip", "no"))
    checks = doctor.run_checks()
    assert [c.name for c in checks] == [
        "python",
        "dns",
        "gateway",
        "ipv4",
        "ipv6",
        "browser",
        "ookla",
        "libreqos",
    ]
    assert checks[4].status == "skip"
    text = doctor.render(checks)
    assert "[FAIL] ipv4" in text and "fix: fix it" in text


def test_doctor_command_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(doctor, "run_checks", lambda: [doctor.Check("dns", "pass", "ok")])
    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor", "--json"])
    assert exc.value.code == 0
    assert json.loads(capsys.readouterr().out)[0]["name"] == "dns"
    monkeypatch.setattr(doctor, "run_checks", lambda: [doctor.Check("dns", "fail", "x")])
    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor"])
    assert exc.value.code == 1


def test_browser_providers_explain_the_extra(monkeypatch):
    def missing(name):
        raise ModuleNotFoundError("No module named 'playwright'", name="playwright")

    monkeypatch.setattr(legacy.importlib, "import_module", missing)
    availability = legacy.FastProvider().available()
    assert availability.status == "setup_required"
    assert "speedcheck[browser]" in availability.reason


def test_setup_without_browser_extra(monkeypatch, capsys):
    import importlib.util

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(SystemExit) as exc:
        cli.main(["setup"])
    assert exc.value.code == 1
    assert "speedcheck[browser]" in capsys.readouterr().err


def test_server_flag_rejected_for_unsupported_provider(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["run", "cloudflare", "--server", "https://x.example"])
    assert exc.value.code == 2
    assert "not supported by: cloudflare" in capsys.readouterr().err


def test_max_data_and_server_reach_run_options(monkeypatch):
    seen = []

    async def fake_run_many(names, opts, progress, registry):
        seen.append((names, opts))
        from speedcheck.models import Method, SpeedResult

        return [SpeedResult(provider=names[0], method=Method("m", "t", "a"))]

    monkeypatch.setattr(cli, "run_many", fake_run_many)
    with pytest.raises(SystemExit):
        cli.main(["run", "librespeed", "--server", "speed.lan", "--max-data", "50", "--json", "-q"])
    names, opts = seen[0]
    assert names == ["librespeed"] and opts.server == "speed.lan" and opts.max_data_mb == 50
