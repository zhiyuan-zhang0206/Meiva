"""The explicit CLI launch builds its config from flags and serves."""

from __future__ import annotations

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
from meiva_meta_harness.derived.memory_search.cli import parse_explicit_config

_REPO = Path(__file__).resolve().parents[4]
_CHILD = Path(__file__).with_name("explicit_launch_child.py")


def test_defaults_derive_from_home(tmp_path: Path) -> None:
    config = parse_explicit_config(["--meiva-home", str(tmp_path)], default_home=Path("/unused"))
    home = tmp_path.resolve()
    assert config.memory_search_data_dir == home / "memory-search"
    assert config.memory_search_pidfile == home / "run" / "memory_search.pid"
    assert config.memory_search_port == 19531
    assert config.embedding_name == "embeddinggemma"
    assert config.bind_host == "127.0.0.1"
    assert config.require_cluster_token is False


def test_explicit_values_win(tmp_path: Path) -> None:
    config = parse_explicit_config(
        [
            "--meiva-home",
            str(tmp_path),
            "--data-dir",
            str(tmp_path / "d"),
            "--port",
            "20001",
            "--embedding-backend",
            "embeddinggemma",
            "--embedding-revision",
            "r1",
            "--max-batch-rows",
            "7",
        ],
        default_home=tmp_path,
    )
    assert config.memory_search_data_dir == tmp_path / "d"
    assert (config.memory_search_port, config.memory_search_max_batch_rows) == (20001, 7)
    assert (config.embedding_name, config.embedding_revision) == ("embeddinggemma", "r1")


def test_invalid_port_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _ = parse_explicit_config(["--port", "0"], default_home=tmp_path)


@pytest.mark.requires_host("linux")
def test_explicit_launch_serves_healthz_without_config_boot(tmp_path: Path) -> None:
    port = port_lease.lease_ports(1, rng=random.SystemRandom())[0]
    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            str(_CHILD),
            "--meiva-home",
            str(tmp_path),
            "--port",
            str(port),
            "--embedding-revision",
            "a" * 40,
        ],
        cwd=_REPO,
        env={**os.environ, "PYTHONPATH": str(_REPO)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 60
        body = b""
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
                    body = r.read()
                    break
            except (urllib.error.URLError, OSError):
                time.sleep(0.2)
        assert proc.poll() is None, proc.stdout.read() if proc.stdout else b""
        assert b'"ok"' in body
    finally:
        proc.terminate()
        _ = proc.wait(timeout=30)


def test_shared_mode_flags_and_fail_closed_validation(tmp_path: Path) -> None:
    token_file = (tmp_path / "cluster.token").resolve()
    rev = "a" * 40
    cfg = parse_explicit_config(
        [
            "--meiva-home",
            str(tmp_path),
            "--bind-host",
            "10.20.30.40",
            "--protected-peer-network",
            "10.20.30.0/24",
            "--require-cluster-token",
            "--cluster-token-file",
            str(token_file),
            "--embedding-endpoint",
            "http://127.0.0.1:9379/v1/embeddings",
            "--embedding-model",
            "gemma",
            "--embedding-revision",
            rev,
        ],
        default_home=tmp_path,
    )
    assert cfg.bind_host == "10.20.30.40"
    assert cfg.require_cluster_token is True
    assert cfg.cluster_token_file == token_file

    with pytest.raises(SystemExit):
        _ = parse_explicit_config(
            ["--meiva-home", str(tmp_path), "--bind-host", "10.20.30.40"],
            default_home=tmp_path,
        )
    with pytest.raises(SystemExit):
        _ = parse_explicit_config(
            [
                "--meiva-home",
                str(tmp_path),
                "--bind-host",
                "10.20.30.40",
                "--protected-peer-network",
                "10.20.30.0/24",
            ],
            default_home=tmp_path,
        )
    with pytest.raises(SystemExit):
        _ = parse_explicit_config(
            [
                "--meiva-home",
                str(tmp_path),
                "--require-cluster-token",
            ],
            default_home=tmp_path,
        )
    with pytest.raises(SystemExit):
        _ = parse_explicit_config(
            [
                "--meiva-home",
                str(tmp_path),
                "--embedding-endpoint",
                "http://10.20.30.40:9379/v1/embeddings",
                "--embedding-model",
                "gemma",
                "--embedding-revision",
                rev,
            ],
            default_home=tmp_path,
        )
