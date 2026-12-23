"""The system `UrlOpener` against a real local listener."""

from __future__ import annotations

import threading
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from meiva_meta_harness.host.net.ports import SYSTEM_URL_OPENER


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return None


@pytest.fixture
def listener_url() -> Iterator[str]:
    """A real HTTP listener on an ephemeral port of the loopback interface."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_system_opener_reads_a_url_and_a_request(listener_url: str) -> None:
    with SYSTEM_URL_OPENER(f"{listener_url}/health", 5.0) as response:
        assert (response.status, response.read()) == (200, b'{"ok": true}')
    request = urllib.request.Request(f"{listener_url}/health")  # noqa: S310 — the loopback listener of this test
    with SYSTEM_URL_OPENER(request, 5.0) as response:
        assert response.headers["Content-Type"] == "application/json"
