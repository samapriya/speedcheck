"""`speedcheck serve`: a read-only Prometheus endpoint over the history store.

Serves ``/metrics`` with the latest saved result for each provider. Pair it with
``speedcheck monitor`` (which writes history) and point Prometheus at it. It
listens on 127.0.0.1 unless ``--host`` says otherwise.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .history import History
from .models import SpeedResult
from .output import to_prometheus


def result_from_dict(data: dict[str, Any]) -> SpeedResult:
    """Rebuild a SpeedResult from its stored JSON."""
    return SpeedResult.from_dict(data)


def latest_per_provider(store: History) -> list[SpeedResult]:
    latest: dict[str, dict[str, Any]] = {}
    for row in store.rows(last=500):
        latest[row.provider] = row.result  # rows are oldest first; later wins
    return [result_from_dict(d) for d in latest.values()]


def make_handler(history_path: str | None) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.split("?")[0] != "/metrics":
                self.send_error(404, "try /metrics")
                return
            with History(history_path) as store:
                body = to_prometheus(latest_per_provider(store)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return None  # quiet

    return Handler


def serve(host: str = "127.0.0.1", port: int = 9283, history_path: str | None = None) -> None:
    server = ThreadingHTTPServer((host, port), make_handler(history_path))
    try:
        server.serve_forever()
    finally:
        server.server_close()
