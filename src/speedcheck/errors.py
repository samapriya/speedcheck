"""Typed errors. Each carries a stable ``code`` that appears in JSON output."""

from __future__ import annotations


class SpeedcheckError(Exception):
    code = "error"
    retryable = False


class NoConnectivity(SpeedcheckError):
    code = "no_connectivity"


class ProviderSetupRequired(SpeedcheckError):
    """A binary, browser or licence acceptance is missing."""

    code = "setup_required"


class ProviderUnavailable(SpeedcheckError):
    """Unexpected response shape, 5xx, missing fields, or the provider is retired."""

    code = "unavailable"
    retryable = True


class ProviderBlocked(SpeedcheckError):
    """403, 429, connection reset or a bot challenge."""

    code = "blocked"


class ProviderTimeout(SpeedcheckError):
    code = "timeout"


class DataCapReached(SpeedcheckError):
    code = "data_cap"


class MeasurementInvalid(SpeedcheckError):
    """The result failed a sanity check."""

    code = "invalid"


class UnknownProvider(SpeedcheckError):
    code = "unknown_provider"
