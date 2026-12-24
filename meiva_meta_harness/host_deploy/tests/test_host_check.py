"""Who is taken for the Host on its control port, over a real listener."""

import json
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import override

import pytest

from base.api_contracts.host.health import HOST_NAME
from base.host.env.process_lifecycle import DeployOperation
from meiva_meta_harness.host_deploy.fs_ops import default_health_probe
from meiva_meta_harness.host_deploy.host_check import AnsweringHost, answering_host

_SHA = "1" * 40


@contextmanager
def _listener(answer: dict[str, object]) -> Generator[int]:
    """A process that answers every request with HTTP 200 and `answer`; its port."""
    body = json.dumps(answer).encode()

    class _Answers(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            _ = self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: object) -> None:
            return

    with HTTPServer(("127.0.0.1", 0), _Answers) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def _answering(port: int, home: Path) -> AnsweringHost | None:
    def lsof(
        args: Sequence[str],
        _env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        del cwd, operation
        assert args[args.index("-p") + 1] == "7"
        # Nothing answers on the first one.
        return 0, f"p7\nf10\nn127.0.0.1:1\nf11\nn127.0.0.1:{port}\n"

    return answering_host(7, home=home, run_subprocess=lsof, probe=default_health_probe)


def test_a_host_of_an_older_release_says_nothing_of_what_runs_beside_its_core(
    tmp_path: Path,
) -> None:
    answer: dict[str, object] = {"name": HOST_NAME, "home": str(tmp_path), "pid": 7, "sha": _SHA}
    with _listener(answer) as port:
        host = _answering(port, tmp_path)
    assert host is not None and host.port == port
    health = host.health
    assert health.sha == _SHA and health.quiescing is False
    assert health.services_down() == () and health.no_agent_database_opens is False


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"name": "memory_indexer", "home": "HOME", "sha": _SHA},
        {"name": HOST_NAME, "home": "/another/home", "sha": _SHA},
        {"name": HOST_NAME, "sha": _SHA},
    ],
    ids=["no identity", "another daemon", "the Host of another home", "no home"],
)
def test_whatever_else_holds_the_port_is_not_the_host(
    tmp_path: Path, answer: dict[str, object]
) -> None:
    said = {key: str(tmp_path) if value == "HOME" else value for key, value in answer.items()}
    with _listener(said) as port:
        assert _answering(port, tmp_path) is None
