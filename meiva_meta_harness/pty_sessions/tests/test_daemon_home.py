from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

from base.paths import repo_root, run_dir
from meiva.support.sessions.backend import PtySessionBackend
from meiva.support.sessions.pty.client import PtyClientConfig
from meiva.support.sessions.pty.paths import ledger_path, lock_path, service_socket_path
from meiva_meta_harness.host.tests.short_tmp import short_tmp as short_tmp
from meiva_meta_harness.pty_sessions import daemon as pty_daemon


def test_pty_daemon_accepts_an_empty_arg_list() -> None:
    assert pty_daemon.parse_args([]) is None


def test_pty_daemon_binds_under_host_home(tmp_path: Path, short_tmp: Path) -> None:
    node_home = (short_tmp / "node-home").resolve()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "MEIVA_NODE_HOME": str(node_home),
        "MEIVA_HOME": str(short_tmp / "meiva-home"),
        "PYTHONPATH": f"{repo_root()}:{os.environ.get('PYTHONPATH', '')}",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "meiva_meta_harness.pty_sessions.daemon",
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
        assert not service_socket_path(run_dir(short_tmp / "meiva-home")).exists()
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
