# Write a provider

A provider is a subclass of `speedcheck.providers.base.Provider`:

```python
from speedcheck.models import Method, SpeedResult
from speedcheck.providers.base import Capability, Provider, ProgressEvent, RunOptions


class MyProvider(Provider):
    name = "myprovider"
    title = "My speed test (example.com)"
    method = Method(
        name="myprovider/1",
        transport="https",
        aggregation="median of 5 transfers",
        streams_down=4,
        streams_up=2,
    )
    capabilities = frozenset({Capability.DOWNLOAD, Capability.UPLOAD})

    async def run(self, opts: RunOptions, progress=lambda e: None) -> SpeedResult:
        progress(ProgressEvent(self.name, "download", mbps=123.4, fraction=0.5))
        ...
        return SpeedResult(provider=self.name, method=self.method, download_mbps=...)
```

Built-ins are registered in `BUILTINS` in `src/speedcheck/registry.py`. A separate
package registers through an entry point:

```toml
[project.entry-points."speedcheck.providers"]
myprovider = "my_package:MyProvider"
```

Rules:

1. Return a `SpeedResult`; never print. Raise a `speedcheck.errors` exception on failure.
2. Every network call has a timeout. The runner also enforces a per-provider deadline.
3. Unmeasured values are `None`, never `0`. Units go in the field names.
4. Only talk to the service being tested. Do not send the user's IP to anyone else.
5. Do not disguise the client to get past a site's bot blocking.
6. Accept an injectable transport or URL so tests can use a fake server; see
   `tests/test_providers.py` for `httpx.MockTransport` and local WebSocket examples.
