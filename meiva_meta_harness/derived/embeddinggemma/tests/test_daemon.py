from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from meiva_meta_harness.derived.embeddinggemma import daemon
from meiva_meta_harness.derived.embeddinggemma.app import create_app
from meiva_meta_harness.derived.embeddinggemma.tests import fakes

_CHILD = Path(__file__).with_name("serve_child.py")
_REPO = Path(__file__).resolve().parents[4]
_READY_DEADLINE_S = 30.0


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _health(port: int) -> dict[str, object] | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1.0) as answer:
            body: dict[str, object] = json.loads(answer.read())
            return body
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        return None


def test_sigterm_closes_the_engine_before_the_process_exits(tmp_path: Path) -> None:
    port = _free_port()
    child = subprocess.Popen(  # noqa: S603 - the interpreter and the repository's own child script
        [sys.executable, str(_CHILD), str(tmp_path), str(port)],
        cwd=_REPO,
        env={"PYTHONPATH": str(_REPO), "PATH": "/usr/bin:/bin"},
    )
    try:
        deadline = time.monotonic() + _READY_DEADLINE_S
        while _health(port) is None:
            assert child.poll() is None, "the served child exited before answering /healthz"
            assert time.monotonic() < deadline, "the served child never answered /healthz"
            time.sleep(0.1)
        child.send_signal(signal.SIGTERM)
        assert child.wait(timeout=_READY_DEADLINE_S) in {0, -signal.SIGTERM}
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert (tmp_path / "closed.marker").read_text() == "closed"


def test_a_server_told_to_require_a_key_exits_when_none_is_found(tmp_path: Path) -> None:
    config = fakes.server_config(tmp_path, require_api_key=True)
    with pytest.raises(RuntimeError, match="API key"):
        daemon.serve(config, open_engine=fakes.opener(fakes.FakeEngine()), api_key=None)


def _credentials_file(tmp_path: Path, text: str, *, mode: int = 0o600) -> Path:
    path = tmp_path / "credentials"
    _ = path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def test_load_api_key_reads_only_its_key_from_the_host_credentials_file(tmp_path: Path) -> None:
    path = _credentials_file(
        tmp_path,
        "OPENAI_API_KEY=other\nMEIVA_EMBEDDINGGEMMA_API_KEY=file-secret\n",
    )
    config = fakes.server_config(tmp_path, credentials_file=path)

    assert daemon.load_api_key(config, uid=os.geteuid()) == "file-secret"


def test_load_api_key_without_a_credentials_file_is_none(tmp_path: Path) -> None:
    assert daemon.load_api_key(fakes.server_config(tmp_path), uid=os.geteuid()) is None


def test_load_api_key_ignores_an_ambient_key(tmp_path: Path) -> None:
    config = fakes.server_config(tmp_path)
    assert daemon.load_api_key(config, uid=os.geteuid()) is None


def test_load_api_key_fails_fast_on_an_unknown_name_or_wrong_mode(tmp_path: Path) -> None:
    unknown = _credentials_file(
        tmp_path, "UNKNOWN_KEY=value\nMEIVA_EMBEDDINGGEMMA_API_KEY=secret\n"
    )
    with pytest.raises(ValueError, match="unknown credential name"):
        daemon.load_api_key(
            fakes.server_config(tmp_path, credentials_file=unknown), uid=os.geteuid()
        )

    wrong_mode = _credentials_file(tmp_path, "MEIVA_EMBEDDINGGEMMA_API_KEY=secret\n", mode=0o644)
    with pytest.raises(ValueError, match="mode 0600"):
        daemon.load_api_key(
            fakes.server_config(tmp_path, credentials_file=wrong_mode), uid=os.geteuid()
        )


def test_a_key_in_the_host_credentials_file_authenticates_a_served_request(
    tmp_path: Path,
) -> None:
    path = _credentials_file(tmp_path, "MEIVA_EMBEDDINGGEMMA_API_KEY=file-secret\n")
    config = fakes.server_config(tmp_path, require_api_key=True, credentials_file=path)
    key = daemon.load_api_key(config, uid=os.geteuid())
    app = create_app(config, open_engine=fakes.opener(fakes.FakeEngine()), api_key=key)
    body = {"model": fakes.MODEL, "input": ["x"], "dimensions": 768}
    with TestClient(app) as client:
        assert client.post("/v1/embeddings", json=body).status_code == 401
        granted = client.post(
            "/v1/embeddings", json=body, headers={"Authorization": "Bearer file-secret"}
        )
        assert granted.status_code == 200
