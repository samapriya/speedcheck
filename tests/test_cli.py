"""CLI behaviour. No network access is needed."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from speedcheck import cli
from speedcheck.models import Method, SpeedResult
from speedcheck.providers.base import Provider, RunOptions
from speedcheck.registry import Registry

M = Method(name="fake/1", transport="https", aggregation="fake")


class Good(Provider):
    name = "good"
    title = "always works"
    method = M

    async def run(self, opts, progress=lambda e: None):
        return SpeedResult(
            provider=self.name, method=self.method, download_mbps=100.0, upload_mbps=10.0
        )


class Bad(Provider):
    name = "bad"
    title = "always fails"
    method = M

    async def run(self, opts, progress=lambda e: None):
        from speedcheck.errors import ProviderBlocked

        raise ProviderBlocked("HTTP 403")


@pytest.fixture
def fake_registry(monkeypatch):
    reg = Registry({"good": f"{__name__}:Good", "bad": f"{__name__}:Bad"}, plugins=False)
    monkeypatch.setattr(cli, "Registry", lambda: reg)
    monkeypatch.setattr(cli, "DEFAULT_PROVIDER", "good")
    monkeypatch.setattr("speedcheck.runner.COOLDOWN_S", 0)

    async def no_sleep(_):
        return None

    monkeypatch.setattr("speedcheck.runner.asyncio.sleep", no_sleep)
    return reg


def run_cli(*argv):
    with pytest.raises(SystemExit) as exc:
        cli.main(list(argv))
    return exc.value.code


# --- version check ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [("0.0.6", "0.0.5", 1), ("0.0.5", "0.0.6", -1), ("1.0", "1.0.0", 0), ("0.1.0rc1", "0.0.9", 1)],
)
def test_compare_versions(a, b, expected):
    assert cli.compare_versions(a, b) == expected


def test_update_notice_never_raises_and_respects_opt_out(monkeypatch):
    monkeypatch.delenv("SPEEDCHECK_NO_UPDATE_CHECK", raising=False)
    import httpx

    def boom(*args, **kwargs):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", boom)
    assert cli.update_notice() is None

    monkeypatch.setattr(cli, "cached_latest_version", lambda: "99.0.0")
    monkeypatch.setattr(cli, "installed_version", lambda: "0.1.0")
    assert "99.0.0" in cli.update_notice()
    monkeypatch.setenv("SPEEDCHECK_NO_UPDATE_CHECK", "1")
    assert cli.update_notice() is None


def test_update_check_asks_pypi_at_most_once_a_day(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "latest_version", lambda: calls.append(1) or "1.2.3")
    assert cli.cached_latest_version() == "1.2.3"
    assert cli.cached_latest_version() == "1.2.3"
    assert len(calls) == 1
    monkeypatch.setattr(cli, "UPDATE_CHECK_EVERY_S", -1)
    cli.cached_latest_version()
    assert len(calls) == 2


# --- process-level behaviour -------------------------------------------------------


def test_import_makes_no_network_call():
    code = (
        "import socket\n"
        "def deny(*a, **k): raise SystemExit('network used at import')\n"
        "socket.socket.connect = deny\n"
        "socket.create_connection = deny\n"
        "import speedcheck, speedcheck.cli, speedcheck.__main__, speedcheck.speedcheck\n"
        "print('ok')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.stdout.strip() == "ok", result.stderr


def test_python_dash_m_help():
    result = subprocess.run(
        [sys.executable, "-m", "speedcheck", "-h"], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "speed tests" in result.stdout


def test_list_runs_offline_and_shows_known_broken():
    code = (
        "import socket, sys\n"
        "def deny(*a, **k): raise SystemExit('network used')\n"
        "socket.socket.connect = deny\n"
        "sys.argv = ['speedcheck', 'list']\n"
        "from speedcheck.cli import main\n"
        "main()\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "cloudflare" in result.stdout
    assert "broken" in result.stdout  # openspeedtest
    assert "ookla" in result.stdout  # setup_required unless Ookla's CLI is installed


def test_does_not_change_working_directory(tmp_path, monkeypatch):
    import importlib
    import os

    monkeypatch.chdir(tmp_path)
    importlib.reload(cli)
    assert os.getcwd() == str(tmp_path)


# --- run -----------------------------------------------------------------------------


def test_unknown_provider_exits_2(fake_registry, capsys):
    assert run_cli("run", "nope") == cli.EXIT_USAGE
    assert "unknown provider 'nope'" in capsys.readouterr().err


def test_no_command_exits_2(capsys):
    assert run_cli() == cli.EXIT_USAGE


def test_run_default_provider_table(fake_registry, capsys):
    assert run_cli("run") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "good" in out and "100.0" in out


def test_run_json_is_one_clean_document(fake_registry, capsys):
    assert run_cli("run", "good", "--json") == cli.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["provider"] == "good"
    assert data["download_mbps"] == 100.0
    assert data["schema_version"] == 1


def test_run_two_providers_partial_exit_and_summary(fake_registry, capsys):
    assert run_cli("run", "good", "bad", "--json") == cli.EXIT_PARTIAL
    data = json.loads(capsys.readouterr().out)
    assert [r["status"] for r in data["results"]] == ["ok", "error"]
    assert data["results"][1]["error"]["code"] == "blocked"
    assert data["summary"]["download_mbps"]["median"] == 100.0


def test_run_all_failed_exits_1(fake_registry, capsys):
    assert run_cli("run", "bad") == cli.EXIT_ALL_FAILED
    assert "HTTP 403" in capsys.readouterr().out


def test_run_all_runs_every_available_provider(fake_registry, capsys):
    assert run_cli("run", "--all", "--csv") == cli.EXIT_PARTIAL
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0].startswith("timestamp,provider")
    assert len(lines) == 3


def test_deprecated_type_flag_still_works(fake_registry, capsys):
    assert run_cli("run", "--type", "good") == cli.EXIT_OK
    assert "deprecated" in capsys.readouterr().err


def test_output_file(fake_registry, tmp_path):
    target = tmp_path / "r.json"
    assert run_cli("run", "good", "--json", "-o", str(target)) == cli.EXIT_OK
    assert json.loads(target.read_text())["provider"] == "good"


def test_no_download_and_no_upload_is_usage_error(fake_registry):
    assert run_cli("run", "--no-download", "--no-upload") == cli.EXIT_USAGE


def test_run_options_are_passed(fake_registry, monkeypatch):
    seen: list[RunOptions] = []

    async def fake_run_many(names, opts, progress, registry):
        seen.append(opts)
        return [SpeedResult(provider="good", method=M)]

    monkeypatch.setattr(cli, "run_many", fake_run_many)
    run_cli("run", "--no-upload", "-4", "--timeout", "5", "--json")
    assert seen[0] == RunOptions(download=True, upload=False, timeout_s=5.0, ip_version=4)


def test_info_alias_and_list_json(fake_registry, capsys):
    assert run_cli("info") == cli.EXIT_OK
    assert "deprecated" in capsys.readouterr().err
    assert run_cli("list", "--json") == cli.EXIT_OK
    rows = json.loads(capsys.readouterr().out)
    assert {r["name"] for r in rows} == {"good", "bad"}


def test_exit_code_rules():
    ok = SpeedResult(provider="a", method=M)
    err = SpeedResult.failed("b", M, "timeout", "slow")
    partial = ok.replace(status="partial")
    assert cli.exit_code([ok]) == 0
    assert cli.exit_code([err]) == 1
    assert cli.exit_code([ok, err]) == 4
    assert cli.exit_code([partial]) == 4
    assert cli.exit_code([]) == 2


def test_progress_printer_is_silent_when_disabled(capsys):
    from speedcheck.providers.base import ProgressEvent

    cli._progress_printer(False)(ProgressEvent("x", "download", mbps=1.0))
    assert capsys.readouterr().err == ""
    emit = cli._progress_printer(True)
    emit(ProgressEvent("x", "download", mbps=12.5))
    emit(ProgressEvent("x", "done"))
    assert "12.5 Mbps" in capsys.readouterr().err
