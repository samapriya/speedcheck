"""The one result type every provider returns.

Rules (see the engineering design, "Result schema"):

* unmeasured fields are ``None``, never zero;
* units live in the key names; megabits are decimal (1 Mbps = 10**6 bit/s);
* ``packet_loss_pct`` (true loss) and ``tcp_retransmit_pct`` (a TCP proxy)
  are never mixed up;
* ``raw`` holds the provider-native payload and is not schema-stable.
"""

from __future__ import annotations

import dataclasses
import json
import types
import typing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

SCHEMA_VERSION = 1

Status = Literal["ok", "partial", "error"]
ResponsivenessClass = Literal["poor", "fair", "good", "excellent"]


@dataclass(frozen=True, slots=True)
class Method:
    """How a number was measured, so results from different providers can be compared."""

    name: str  # e.g. "cloudflare-blocks/1", "ndt7/0.11"
    transport: str  # "https", "wss", "binary", "browser"
    aggregation: str  # e.g. "p90 of requests >= 10 ms", "mean over test"
    streams_down: int | None = None
    streams_up: int | None = None
    overhead_factor: float = 1.0


@dataclass(frozen=True, slots=True)
class ServerInfo:
    name: str | None = None
    host: str | None = None
    city: str | None = None
    country: str | None = None
    colo: str | None = None


@dataclass(frozen=True, slots=True)
class ClientInfo:
    ip: str | None = None
    asn: int | None = None
    isp: str | None = None
    ip_version: int | None = None
    interface_type: str | None = None


@dataclass(frozen=True, slots=True)
class ConnectionInfo:
    """The local link the test ran over. The Wi-Fi network name is never recorded."""

    interface: str | None = None
    kind: Literal["wifi", "ethernet", "cellular", "vpn", "other"] | None = None
    adapter: str | None = None
    link_rate_mbps: float | None = None
    vpn: bool | None = None
    wifi_standard: str | None = None
    wifi_band: str | None = None
    wifi_channel: int | None = None
    wifi_signal_pct: int | None = None
    wifi_rssi_dbm: int | None = None


@dataclass(frozen=True, slots=True)
class ErrorInfo:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class SpeedResult:
    provider: str
    method: Method
    status: Status = "ok"
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    error: ErrorInfo | None = None
    download_mbps: float | None = None
    upload_mbps: float | None = None
    latency_idle_ms: float | None = None
    jitter_ms: float | None = None
    latency_loaded_down_ms: float | None = None
    latency_loaded_up_ms: float | None = None
    latency_loaded_p95_ms: float | None = None
    latency_gateway_ms: float | None = None
    rpm: int | None = None
    responsiveness_class: ResponsivenessClass | None = None
    packet_loss_pct: float | None = None
    tcp_retransmit_pct: float | None = None
    bytes_sent: int = 0
    bytes_received: int = 0
    duration_s: float = 0.0
    server: ServerInfo | None = None
    client: ClientInfo | None = None
    connection: ConnectionInfo | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        """Plain JSON-ready dict; timestamps become ISO 8601 strings in UTC."""
        data = dataclasses.asdict(self)
        data["timestamp"] = self.timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return data

    def to_json(self, **kwargs: Any) -> str:
        return json.dumps(self.to_dict(), **kwargs)

    def replace(self, **changes: Any) -> SpeedResult:
        return dataclasses.replace(self, **changes)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SpeedResult:
        """Rebuild a result from ``to_dict()`` output (e.g. a history row)."""
        fields = {k: v for k, v in data.items() if k in {f.name for f in dataclasses.fields(cls)}}
        fields["method"] = Method(**fields["method"])
        fields["timestamp"] = datetime.fromisoformat(
            str(fields["timestamp"]).replace("Z", "+00:00")
        )
        nested = (
            ("server", ServerInfo),
            ("client", ClientInfo),
            ("connection", ConnectionInfo),
            ("error", ErrorInfo),
        )
        for key, nested_cls in nested:
            if isinstance(fields.get(key), dict):
                fields[key] = nested_cls(**fields[key])
        return cls(**fields)

    @classmethod
    def failed(
        cls, provider: str, method: Method, code: str, message: str, **fields: Any
    ) -> SpeedResult:
        return cls(
            provider=provider,
            method=method,
            status="error",
            error=ErrorInfo(code, message),
            **fields,
        )


# --- JSON Schema ---------------------------------------------------------------
# Generated from the dataclasses so it cannot drift; the committed copy in
# schema/ is checked against this in the tests.


def _schema_for(tp: Any, defs: dict[str, Any]) -> dict[str, Any]:
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin in (typing.Union, types.UnionType):
        options = [_schema_for(a, defs) for a in args if a is not type(None)]
        schema = options[0] if len(options) == 1 else {"anyOf": options}
        if type(None) in args:
            return {"anyOf": [schema, {"type": "null"}]}
        return schema
    if origin is Literal:
        return {"enum": list(args)}
    if origin is dict:
        return {"type": "object"}
    if tp is str:
        return {"type": "string"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if tp is datetime:
        return {"type": "string", "format": "date-time"}
    if dataclasses.is_dataclass(tp):
        name = typing.cast(type, tp).__name__
        if name not in defs:
            defs[name] = {}  # placeholder against recursion
            defs[name] = _object_schema(tp, defs)
        return {"$ref": f"#/$defs/{name}"}
    raise TypeError(f"no JSON Schema mapping for {tp!r}")


def _object_schema(cls: Any, defs: dict[str, Any]) -> dict[str, Any]:
    hints = typing.get_type_hints(cls)
    props = {f.name: _schema_for(hints[f.name], defs) for f in dataclasses.fields(cls)}
    return {
        "type": "object",
        "properties": props,
        "required": [f.name for f in dataclasses.fields(cls)],
        "additionalProperties": False,
    }


def json_schema() -> dict[str, Any]:
    """JSON Schema (2020-12) for ``SpeedResult.to_dict()`` output."""
    defs: dict[str, Any] = {}
    root = _object_schema(SpeedResult, defs)
    root["properties"]["schema_version"] = {"const": SCHEMA_VERSION}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://github.com/samapriya/speedcheck/schema/speedresult-{SCHEMA_VERSION}.json",
        "title": "speedcheck SpeedResult",
        **root,
        "$defs": dict(sorted(defs.items())),
    }


if __name__ == "__main__":  # python -m speedcheck.models > schema/speedresult-1.json
    print(json.dumps(json_schema(), indent=2))
