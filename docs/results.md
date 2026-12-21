# Result format

Every provider returns the same structure. `speedcheck run --json` prints it for one provider,
or `{"schema_version": 1, "results": [...], "summary": {...}}` for several. The JSON Schema is
in [`schema/speedresult-1.json`](https://github.com/samapriya/speedcheck/blob/main/schema/speedresult-1.json).

Rules:

- **Not measured is `null`, never `0`.**
- **Units are in the field names.** Megabits are decimal: 1 Mbps = 1,000,000 bit/s.
- **`raw` is provider-specific** and may change between versions. Everything else is stable
  within a `schema_version`.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | `1` |
| `provider` | string | `cloudflare`, `mlab`, ... |
| `timestamp` | string | Start of the test, UTC, ISO 8601 |
| `status` | `ok` / `partial` / `error` | `partial`: some measurements failed or were discarded |
| `error` | object or null | `code` and `message`; codes below |
| `download_mbps`, `upload_mbps` | number | Throughput |
| `latency_idle_ms`, `jitter_ms` | number | On an idle line |
| `latency_loaded_down_ms`, `latency_loaded_up_ms` | number | Median latency while downloading / uploading |
| `latency_loaded_p95_ms` | number | 95th percentile of the worse direction |
| `latency_gateway_ms` | number | Median ping to your router, measured before the test |
| `rpm`, `responsiveness_class` | integer, string | Responsiveness and its class |
| `packet_loss_pct` | number | True packet loss |
| `tcp_retransmit_pct` | number | TCP retransmitted bytes / bytes sent (a proxy, not loss) |
| `bytes_sent`, `bytes_received` | integer | Data used |
| `duration_s` | number | Wall time of the test |
| `server` | object | `name`, `host`, `city`, `country`, `colo` |
| `client` | object | `ip`, `asn`, `isp`, `ip_version`, `interface_type` |
| `method` | object | `name`, `transport`, `aggregation`, `streams_down`, `streams_up`, `overhead_factor` |
| `raw` | object | Provider-specific details |

## Error codes

| Code | Meaning |
| --- | --- |
| `no_connectivity` | Could not reach the service at all |
| `setup_required` | A binary, the browser extra, a licence acceptance or `--server` is missing |
| `unavailable` | Unexpected response, server error, or the provider is known broken |
| `blocked` | HTTP 403 or 429, or a connection reset |
| `timeout` | The provider did not finish within `--timeout` |
| `invalid` | The result failed a sanity check |
