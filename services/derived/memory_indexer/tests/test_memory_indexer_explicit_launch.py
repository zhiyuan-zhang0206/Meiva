"""The explicit CLI launch builds its inputs from flags and serves /healthz with no `ConfigBoot`."""

from __future__ import annotations

import json
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from base.host.env import port_lease
from services.derived.memory_indexer.cli import parse_explicit_launch

_REPO = Path(__file__).resolve().parents[4]
_NO_CONFIG_BOOT = (
    "import sys\n"
    "import base.config as c\n"
    "def refuse(*_a, **_k):\n"
    "    raise AssertionError('ConfigBoot must not be built in explicit launch')\n"
    "c.ConfigBoot.__init__ = refuse\n"
    "from services.derived.memory_indexer import daemon\n"
    "daemon.main(sys.argv[1:])\n"
)


def test_defaults_derive_from_home(tmp_path: Path) -> None:
    launch = parse_explicit_launch(["--home", str(tmp_path)], default_home=tmp_path, environ={})
    home = tmp_path.resolve()
    assert launch.endpoint.pidfile == home / "run" / "memory_indexer.pid"
    assert launch.memory_dir.name == "memory"
    assert launch.inputs.backend_name == "numpy"
    assert launch.inputs.embedding_name == "gemini"


def test_keys_come_from_the_environment_never_flags(tmp_path: Path) -> None:
    launch = parse_explicit_launch([], default_home=tmp_path, environ={"GEMINI_API_KEY": " k1 "})
    assert launch.inputs.api_key == "k1"


def test_embeddinggemma_flags_build_its_config(tmp_path: Path) -> None:
    launch = parse_explicit_launch(
        [
            "--embedding-backend",
            "embeddinggemma",
            "--embedding-url",
            "http://127.0.0.1:8080/v1/embeddings",
            "--embedding-model",
            "gemma",
            "--embedding-revision",
            "0" * 40,
            "--health-port",
            "8199",
        ],
        default_home=tmp_path,
        environ={"MEIVA_EMBEDDINGGEMMA_API_KEY": "sekret"},
    )
    config = launch.inputs.embeddinggemma_config
    assert config is not None
    assert (config.endpoint, config.model, config.api_key) == (
        "http://127.0.0.1:8080/v1/embeddings",
        "gemma",
        "sekret",
    )
    assert launch.endpoint.health_port == 8199


def test_embeddinggemma_without_its_target_is_a_usage_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(
            ["--embedding-backend", "embeddinggemma"], default_home=tmp_path, environ={}
        )


def test_explicit_launch_serves_healthz_without_config_boot(tmp_path: Path) -> None:
    port = port_lease.lease_ports(1, rng=random.SystemRandom())[0]
    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            _NO_CONFIG_BOOT,
            "--home",
            str(tmp_path),
            "--health-port",
            str(port),
            "--memory-dir",
            str(tmp_path / "memory"),
        ],
        cwd=_REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 60
        payload: object = None
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
                    payload = json.loads(r.read())
                    break
            except (urllib.error.URLError, OSError):
                time.sleep(0.2)
        assert proc.poll() is None, proc.stdout.read() if proc.stdout else b""
        assert isinstance(payload, dict)
    finally:
        proc.terminate()
        _ = proc.wait(timeout=30)
