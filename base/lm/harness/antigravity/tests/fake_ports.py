"""A CLI that answers on one local port while a tool below it answers on a lower one."""

from __future__ import annotations

import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class _Answer(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        _ = self.wfile.write(b"{}")


def main() -> None:
    servers = [HTTPServer(("127.0.0.1", 0), _Answer) for _ in range(2)]
    low, high = sorted(servers, key=lambda server: server.server_port)
    own, other = (high, low) if os.fork() else (low, high)
    other.server_close()
    if own is high:
        _ = sys.stdout.write(f"{own.server_port}\n")
        _ = sys.stdout.flush()
    own.serve_forever()


if __name__ == "__main__":
    main()
