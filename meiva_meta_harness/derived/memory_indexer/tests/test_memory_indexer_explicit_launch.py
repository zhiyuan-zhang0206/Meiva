"""The explicit CLI launch builds its inputs from flags and serves /healthz."""

from __future__ import annotations

import os
import random
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.host.env.tests import port_lease
from meiva_meta_harness.derived.memory_indexer.cli import parse_explicit_launch

_REPO = Path(__file__).resolve().parents[4]
_CHILD = Path(__file__).with_name("explicit_launch_child.py")


def test_defaults_derive_from_home(tmp_path: Path) -> None:
    launch = parse_explicit_launch(
        ["--meiva-home", str(tmp_path)], default_home=tmp_path, uid=os.geteuid()
    )
    home = tmp_path.resolve()
    assert launch.endpoint.pidfile == home / "run" / "memory_indexer.pid"
    assert launch.memory_dir.name == "memory"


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


def test_legacy_embedding_backend_flag_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(
            ["--embedding-backend", "legacy"], default_home=tmp_path, uid=os.geteuid()
        )


def test_require_api_key_fails_fast_when_gemini_key_is_missing(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(["--require-api-key"], default_home=tmp_path, uid=os.geteuid())
    path = _credentials(tmp_path, "GEMINI_API_KEY=k1\n")
    launch = parse_explicit_launch(
        ["--credentials-file", str(path), "--require-api-key"],
        default_home=tmp_path,
        uid=os.geteuid(),
    )
    assert launch.inputs.api_key == "k1"
    (tmp_path / "other").mkdir()
    other_file = _credentials(tmp_path / "other", "OPENAI_API_KEY=k2\n")
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(
            ["--credentials-file", str(other_file), "--require-api-key"],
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


def test_token_file_loads_strictly_and_stays_out_of_repr(tmp_path: Path) -> None:
    token = "t" * 40
    token_path = tmp_path / "meiva.token"
    _ = token_path.write_text(f"{token}\n", encoding="utf-8")
    token_path.chmod(0o600)
    launch = parse_explicit_launch(
        ["--token-file", str(token_path)], default_home=tmp_path, uid=os.geteuid()
    )
    assert launch.inputs.cluster_token == token
    assert token not in repr(launch.inputs)

    without = parse_explicit_launch([], default_home=tmp_path, uid=os.geteuid())
    assert without.inputs.cluster_token is None

    symlink_path = tmp_path / "link.token"
    symlink_path.symlink_to(token_path)
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(
            ["--token-file", str(symlink_path)], default_home=tmp_path, uid=os.geteuid()
        )

    token_path.chmod(0o644)
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(
            ["--token-file", str(token_path)], default_home=tmp_path, uid=os.geteuid()
        )

    token_path.chmod(0o600)
    _ = token_path.write_text("short\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        _ = parse_explicit_launch(
            ["--token-file", str(token_path)], default_home=tmp_path, uid=os.geteuid()
        )


def test_explicit_launch_serves_healthz(tmp_path: Path) -> None:
    # The search port has no listener: the default address may be this machine's real index.
    port, search_port = port_lease.lease_ports(2, rng=random.SystemRandom())
    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            str(_CHILD),
            "--meiva-home",
            str(tmp_path),
            "--health-port",
            str(port),
            "--search-uri",
            f"http://127.0.0.1:{search_port}",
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
        payload: dict[str, object] | None = None
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                reply = httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=2)
                payload = TypeAdapter(dict[str, object]).validate_json(reply.content)
                break
            except httpx.TransportError:
                time.sleep(0.2)
        assert proc.poll() is None, proc.stdout.read() if proc.stdout else b""
        assert payload is not None
    finally:
        proc.terminate()
        _ = proc.wait(timeout=30)
