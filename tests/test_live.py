"""Live tests against the real services. Skipped unless run with ``-m live``.

Assertions are deliberately loose: the point is to notice when a provider
changes its API (as Cloudflare's /meta and download size cap did), not to
judge the line speed of the machine running the test.
"""

import json

import pytest

import speedcheck
from speedcheck.models import json_schema

pytestmark = pytest.mark.live


def _validate_shape(result):
    data = result.to_dict()
    assert set(json_schema()["required"]) == set(data)
    json.dumps(data)


@pytest.mark.parametrize("provider", ["cloudflare", "mlab"])
def test_provider_returns_a_sane_result(provider):
    result = speedcheck.run(provider, timeout_s=90)
    assert result.status == "ok", result.error
    _validate_shape(result)
    assert result.download_mbps and result.download_mbps > 1
    assert result.upload_mbps and result.upload_mbps > 0.5
    assert result.latency_idle_ms and 0 < result.latency_idle_ms < 2000
    assert result.bytes_received > 0
