"""The default effects of a deploy against real children and a real listener."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import override

from meiva_meta_harness.host_deploy.fs_ops import default_run_subprocess

_POST_CHILD = Path(__file__).with_name("post_child.py")


class _Server(HTTPServer):
    def __init__(self, status: int) -> None:
        super().__init__(("127.0.0.1", 0), _Answer)
        self.status = status
        self.seen: list[tuple[str, str | None]] = []


class _Answer(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        assert isinstance(self.server, _Server)
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.send_response(self.server.status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        _ = self.wfile.write(b"{}")

    @override
    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextmanager
def _serving(status: int) -> Generator[_Server]:
    with _Server(status) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def test_a_request_to_the_local_host_never_goes_through_a_proxy() -> None:
    with _serving(200) as host, _serving(502) as proxy:
        address = f"http://127.0.0.1:{proxy.server_port}"
        unproxied = {
            key: value for key, value in os.environ.items() if not key.lower().endswith("_proxy")
        }
        done = subprocess.run(  # noqa: S603 - this interpreter and a file of the repository
            [sys.executable, str(_POST_CHILD), f"http://127.0.0.1:{host.server_port}/quiesce"],
            env={**unproxied, "HTTP_PROXY": address, "http_proxy": address},
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    # The proxy would also have been given the token of the Host.
    assert proxy.seen == []
    assert host.seen == [("/quiesce", "Bearer host-token")]
    assert done.stdout == "200"


def test_output_that_is_not_utf8_does_not_hide_how_a_command_ended() -> None:
    script = "printf 'linker: caf\\351 missing' >&2; exit 3"
    code, output = default_run_subprocess(["/bin/sh", "-c", script])
    assert code == 3
    assert output == "linker: caf\ufffd missing"
