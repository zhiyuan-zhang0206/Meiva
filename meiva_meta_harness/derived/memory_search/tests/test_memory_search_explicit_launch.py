"""The explicit CLI launch builds its config from flags and serves."""

from __future__ import annotations

import http.client
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from base.host.boundary.untyped import object_of
from base.host.env.tests import port_lease
from meiva_meta_harness.derived.memory_search.cli import parse_explicit_config

_REPO = Path(__file__).resolve().parents[4]
_CHILD = Path(__file__).with_name("explicit_launch_child.py")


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
                opened = object_of(
                    urllib.request.urlopen, f"http://127.0.0.1:{port}/healthz", timeout=2
                )
                assert isinstance(opened, http.client.HTTPResponse)
                with opened as r:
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
    token_file = (tmp_path / "meiva.token").resolve()
    cfg = parse_explicit_config(
        [
            "--meiva-home",
            str(tmp_path),
            "--bind-host",
            "10.20.30.40",
            "--protected-peer-network",
            "10.20.30.0/24",
            "--require-auth",
            "--token-file",
            str(token_file),
        ],
        default_home=tmp_path,
    )
    assert cfg.bind_host == "10.20.30.40"
    assert cfg.require_auth is True
    assert cfg.token_file == token_file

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
                "--require-auth",
            ],
            default_home=tmp_path,
        )
