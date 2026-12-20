from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

from base.host.tests.short_tmp import short_tmp as short_tmp
from base.paths import repo_root, run_dir
from base.sessions.backend import PtySessionBackend
from base.sessions.pty.client import PtyClientConfig
from base.sessions.pty.paths import ledger_path, lock_path, service_socket_path
from services.agent_runner.pty_sessions import daemon as pty_daemon


def test_pty_daemon_parse_args_defaults_to_none(tmp_path: Path) -> None:
    assert pty_daemon.parse_args([]) is None
    example = tmp_path / "example-home"
    assert pty_daemon.parse_args(["--home", str(example)]) == example


def test_pty_daemon_home_cli_binds_under_explicit_node_home(
    tmp_path: Path, short_tmp: Path
) -> None:
    node_home = (short_tmp / "node-home").resolve()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "PYTHONPATH": f"{repo_root()}:{os.environ.get('PYTHONPATH', '')}",
    }
    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-m",
            "services.agent_runner.pty_sessions.daemon",
            "--home",
            str(node_home),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        run = run_dir(node_home)
        sock = service_socket_path(run)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if sock.exists() and lock_path(run).exists():
                break
            time.sleep(0.05)
        assert sock.exists(), f"expected pty socket at {sock}"
        assert lock_path(run).exists(), f"expected pty lock at {lock_path(run)}"
        backend = PtySessionBackend(PtyClientConfig(socket_path=sock), node_home)
        assert backend.service_available()
        assert backend.new_session("cli-home-check", "", tmp_path, env={"TERM": "dumb"})
        assert ledger_path(run).exists()
        ok, _ = backend.kill_session("cli-home-check", graceful=False)
        assert ok
    finally:
        proc.terminate()
        with suppress(subprocess.TimeoutExpired):
            _ = proc.wait(timeout=5.0)
        if proc.poll() is None:
            proc.kill()
            _ = proc.wait(timeout=2.0)
