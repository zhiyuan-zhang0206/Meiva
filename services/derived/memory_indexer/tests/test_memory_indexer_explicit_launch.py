"""The explicit CLI launch builds its inputs from flags and serves /healthz."""

from __future__ import annotations

import json
import os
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
_CHILD = Path(__file__).with_name("explicit_launch_child.py")


def test_defaults_derive_from_home(tmp_path: Path) -> None:
    launch = parse_explicit_launch(
        ["--meiva-home", str(tmp_path)], default_home=tmp_path, uid=os.geteuid()
    )
    home = tmp_path.resolve()
    assert launch.endpoint.pidfile == home / "run" / "memory_indexer.pid"
    assert launch.memory_dir.name == "memory"
    assert launch.inputs.backend_name == "numpy"
    assert launch.inputs.embedding_name == "gemini"


def _credentials(tmp_path: Path, text: str, *, mode: int = 0o600) -> Path:
    path = tmp_path / "credentials"
    _ = path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def test_keys_come_from_the_credentials_file_never_flags(tmp_path: Path) -> None:
    path = _credentials(tmp_path, "GEMINI_API_KEY=k1\n")
    launch = parse_explicit_launch(
        ["--credentials-file", str(path)], default_home=tmp_path, uid=os.geteuid()
    )
    assert launch.inputs.api_key == "k1"
    without_file = parse_explicit_launch([], default_home=tmp_path, uid=os.geteuid())
    assert without_file.inputs.api_key is None


def test_embeddinggemma_flags_build_its_config(tmp_path: Path) -> None:
    path = _credentials(tmp_path, "MEIVA_EMBEDDINGGEMMA_API_KEY=sekret\n")
    launch = parse_explicit_launch(
        [
            "--credentials-file",
            str(path),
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
        uid=os.geteuid(),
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
            ["--embedding-backend", "embeddinggemma"], default_home=tmp_path, uid=os.geteuid()
        )


def test_require_api_key_fails_fast_when_the_selected_backends_key_is_missing(
    tmp_path: Path,
) -> None:
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(["--require-api-key"], default_home=tmp_path, uid=os.geteuid())
    path = _credentials(tmp_path, "GEMINI_API_KEY=k1\n")
    launch = parse_explicit_launch(
        ["--credentials-file", str(path), "--require-api-key"],
        default_home=tmp_path,
        uid=os.geteuid(),
    )
    assert launch.inputs.api_key == "k1"
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(
            [
                "--credentials-file",
                str(path),
                "--embedding-backend",
                "embeddinggemma",
                "--embedding-url",
                "http://127.0.0.1:8080/v1/embeddings",
                "--embedding-model",
                "gemma",
                "--embedding-revision",
                "0" * 40,
                "--require-api-key",
            ],
            default_home=tmp_path,
            uid=os.geteuid(),
        )


def test_credentials_file_uses_the_shared_strict_reader(tmp_path: Path) -> None:
    unknown = _credentials(tmp_path, "UNKNOWN_KEY=value\n")
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(
            ["--credentials-file", str(unknown)], default_home=tmp_path, uid=os.geteuid()
        )
    wrong_mode = _credentials(tmp_path, "GEMINI_API_KEY=k1\n", mode=0o644)
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(
            ["--credentials-file", str(wrong_mode)], default_home=tmp_path, uid=os.geteuid()
        )


def test_explicit_launch_serves_healthz(tmp_path: Path) -> None:
    port = port_lease.lease_ports(1, rng=random.SystemRandom())[0]
    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            str(_CHILD),
            "--meiva-home",
            str(tmp_path),
            "--health-port",
            str(port),
            "--memory-dir",
            str(tmp_path / "memory"),
        ],
        cwd=_REPO,
        env={**os.environ, "PYTHONPATH": str(_REPO)},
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
