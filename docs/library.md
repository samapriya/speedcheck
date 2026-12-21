# Python API

```python
import speedcheck

result = speedcheck.run("cloudflare")
if result.ok:
    print(result.download_mbps, result.upload_mbps, result.latency_idle_ms)
else:
    print(result.error.code, result.error.message)

print(result.to_json(indent=2))
```

Options are the same as the CLI's, as keyword arguments:

```python
speedcheck.run("librespeed", server="https://speed.lan/", upload=False, timeout_s=30)
speedcheck.run("mlab", max_data_mb=200, ip_version=4)
```

Provider failures come back as a result with `status="error"`; they are not raised. An unknown
provider name raises `speedcheck.errors.UnknownProvider`.

## Async

```python
result = await speedcheck.arun("mlab")
```

## Several providers, with progress

```python
import asyncio
from speedcheck.providers.base import RunOptions
from speedcheck.runner import run_many


def show(event):
    print(event.provider, event.phase, event.mbps)


results = asyncio.run(run_many(["cloudflare", "mlab"], RunOptions(), show))
```

## History

```python
from speedcheck.history import History, parse_since

with History() as store:
    for row in store.rows(since=parse_since("7d"), providers=["cloudflare"]):
        print(row.ts_utc, row.values["download_mbps"])
```
