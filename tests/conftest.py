import os

import pytest

# Never let a test trigger the PyPI update check.
os.environ["SPEEDCHECK_NO_UPDATE_CHECK"] = "1"


def pytest_collection_modifyitems(config, items):
    if "live" in (config.getoption("-m") or ""):
        return
    skip_live = pytest.mark.skip(reason="live test; run with -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture(autouse=True)
def _private_data_dir(tmp_path, monkeypatch):
    """History and the update-check cache go to a temporary folder, never the user's."""
    monkeypatch.setenv("SPEEDCHECK_DATA_DIR", str(tmp_path / "speedcheck-data"))


@pytest.fixture(autouse=True)
def _no_real_gateway_ping(request, monkeypatch):
    """CLI tests must not ping the machine's real router (slow, machine-specific)."""
    if "live" in request.keywords or request.node.get_closest_marker("real_gateway"):
        return
    monkeypatch.setattr("speedcheck.gateway.gateway_latency", lambda count=5: (None, None))
    # Likewise the real adapter detection (several seconds of PowerShell on Windows).
    monkeypatch.setattr("speedcheck.context.connection_context", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_libreqos_lookup(request, monkeypatch):
    """Looking for the LibreQoS client starts WSL on Windows: tests see it as absent."""
    if "live" in request.keywords:
        return
    from speedcheck.providers import libreqos

    monkeypatch.setattr(libreqos, "find_command", lambda: None)
    monkeypatch.setattr(libreqos.LibreQoSProvider, "_looked", True)
    monkeypatch.setattr(libreqos.LibreQoSProvider, "_cached", None)
