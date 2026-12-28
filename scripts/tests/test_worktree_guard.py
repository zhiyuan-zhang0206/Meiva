"""Tests for meiva_meta_harness/operations/toolchain/git/worktree_guard.py — the `git worktree remove` guard."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

from meiva.support.sessions.pty import client
from meiva_meta_harness.host.tests.short_tmp import short_tmp as short_tmp
from meiva_meta_harness.pty_sessions.tests.pty_service import (
    FakePtyService,
    PtyServiceProcess,
    service_socket,
)


def _run_guard(target: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """Invoke the real guard script the way cleanup does — from inside the
    target, through a transient shell — with `env` on top of the test's environment."""
    script = (
        Path(__file__).resolve().parents[2] / "scripts" / "host_ops" / "check_worktree_remove.py"
    )
    return subprocess.run(  # noqa: S603 — test-owned interpreter, fixture path, no untrusted input
        ["/bin/sh", "-c", f'cd "{target}" && "{sys.executable}" "{script}" "{target}"'],
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        check=False,
    )


def _session_row(cwd: Path) -> dict[str, object]:
    """One session as the service lists it, started in `cwd`."""
    return {
        "name": "1",
        "pid": 4242,
        "create_time": 0.0,
        "starttime": None,
        "cmd": "/bin/bash -l -i",
        "cwd": str(cwd),
        "started_at": 0.0,
        "generation": None,
    }


def test_invocation_shell_inside_target_does_not_self_refuse(tmp_path: Path) -> None:
    """`cd <worktree> && check` puts the invoking shell's cwd inside the
    target; that chain is the remover itself, not a live anchor. The false
    REFUSE it produced pushed callers toward `--force` — how a real anchor gets
    missed."""
    target = tmp_path / "worktrees" / "wt-under-test"
    target.mkdir(parents=True)
    result = _run_guard(target)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith("OK")


def test_pipeline_sibling_consumer_is_not_an_anchor(tmp_path: Path) -> None:
    """Cleanup often pipes the guard's output — `cd T &&
    check T 2>&1 | tail`. The consumer (`tail` / `cat`) is the caller's
    SIBLING, not an ancestor; it shares the invocation's process group and
    must not read as an anchor. `rc=` echoes the guard's own status through
    the pipe."""
    target = tmp_path / "worktrees" / "wt-under-test"
    target.mkdir(parents=True)
    script = (
        Path(__file__).resolve().parents[2] / "scripts" / "host_ops" / "check_worktree_remove.py"
    )
    result = subprocess.run(  # noqa: S603 — test-owned interpreter, fixture path, no untrusted input
        [
            "/bin/sh",
            "-c",
            f'cd "{target}" && {{ "{sys.executable}" "{script}" "{target}"; echo "rc=$?"; }} 2>&1 | cat',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert "rc=0" in result.stdout, result.stdout + result.stderr
    assert f"OK {target}" in result.stdout, result.stdout + result.stderr


def test_true_anchor_still_refuses_from_inside_invocation(tmp_path: Path) -> None:
    """The invoking-chain exclusion must not weaken the guard: an unrelated
    process genuinely anchored in the target still refuses."""
    target = tmp_path / "worktrees" / "wt-under-test"
    target.mkdir(parents=True)
    sleeper = subprocess.Popen(["sleep", "30"], cwd=target, start_new_session=True)
    try:
        time.sleep(0.5)  # let psutil observe the sleeper's cwd
        result = _run_guard(target)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "REFUSE" in result.stdout and str(target) in result.stdout
    finally:
        sleeper.kill()
        sleeper.wait()


def test_a_live_pty_session_started_in_the_target_refuses(tmp_path: Path, short_tmp: Path) -> None:
    """The service runs in the host home, not in the Meiva home. The shell here has left the
    target, so the process scan has nothing to report: only the service still knows where the
    session was started."""
    target = tmp_path / "worktrees" / "wt-under-test"
    target.mkdir(parents=True)
    meiva_home, host_home = short_tmp / "meiva", short_tmp / "host"
    meiva_home.mkdir()
    host_home.mkdir()
    homes = {"MEIVA_HOME": str(meiva_home), "MEIVA_NODE_HOME": str(host_home)}
    service = PtyServiceProcess(host_home)
    service.start()
    try:
        config = client.PtyClientConfig(socket_path=service_socket(host_home))
        _ = client.create_session(
            "anchored", str(target), {}, "cd / && exec sleep 60", config=config
        )
        [session] = client.list_sessions(socket_path=config.socket_path)
        shell = psutil.Process(session.pid)
        deadline = time.monotonic() + 20
        while shell.cwd() != "/":
            assert time.monotonic() < deadline, f"the shell never left {shell.cwd()}"
            time.sleep(0.02)

        anchored = _run_guard(target, **homes)
        _ = client.kill("anchored", graceful=False, socket_path=config.socket_path)
        released = _run_guard(target, **homes)
    finally:
        service.stop()
    assert anchored.returncode == 1, anchored.stdout + anchored.stderr
    assert anchored.stdout.startswith(f"REFUSE {target}: 1 live anchor(s)")
    assert f"pty session 'anchored' (pid {session.pid})" in anchored.stdout
    assert released.returncode == 0, released.stdout + released.stderr


def test_a_host_home_named_through_a_link_is_the_home_the_service_runs_in(
    tmp_path: Path, short_tmp: Path
) -> None:
    """The service resolves its home before it derives the socket path, and that path depends
    on the length of the home. The link here is too long for a socket path, the home is not."""
    target = tmp_path / "worktrees" / "wt-under-test"
    target.mkdir(parents=True)
    host_home = (short_tmp / "host").resolve()
    (host_home / "run").mkdir(parents=True)
    link = short_tmp / ("long-" * 20)
    link.symlink_to(host_home)
    service = FakePtyService(service_socket(host_home), [_session_row(target)])
    try:
        result = _run_guard(target, MEIVA_NODE_HOME=str(link))
    finally:
        service.close()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "pty session '1'" in result.stdout


def test_a_service_that_gives_no_answer_is_not_a_clean_verdict(
    tmp_path: Path, short_tmp: Path
) -> None:
    """A service that hangs up may hold a session in the target: the guard must not pass."""
    target = tmp_path / "worktrees" / "wt-under-test"
    target.mkdir(parents=True)
    host_home = short_tmp / "host"
    (host_home / "run").mkdir(parents=True)

    def hang_up(server: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while True:
                server.accept()[0].close()

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(service_socket(host_home)))
        server.listen()
        threading.Thread(target=hang_up, args=(server,), daemon=True).start()
        result = _run_guard(target, MEIVA_NODE_HOME=str(host_home))
    assert result.returncode != 0, result.stdout + result.stderr
    assert "OK" not in result.stdout
    assert "ServiceUnavailableError" in result.stderr


def test_a_python_without_psutil_gets_its_own_exit_code_and_says_what_to_run(
    tmp_path: Path,
) -> None:
    """A system python lacks psutil. That is no verdict: exit 1 reads as REFUSE, which
    is what the crash used to look like."""
    script = (
        Path(__file__).resolve().parents[2] / "scripts" / "host_ops" / "check_worktree_remove.py"
    )
    # A `psutil` that cannot be imported, first on the child's path: what a system python is.
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "psutil.py").write_text("raise ModuleNotFoundError('psutil', name='psutil')\n")
    env = {**os.environ, "PYTHONPATH": str(blocked)}
    result = subprocess.run(  # noqa: S603 - test-owned interpreter and fixture path
        [sys.executable, str(script), str(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert result.stdout == ""
    assert "MISSING DEPENDENCY psutil" in result.stderr
    assert ".venv/bin/python scripts/host_ops/check_worktree_remove.py" in result.stderr


# Runs the real script with every outbound channel replaced by a recorder that
# raises, and reports what was touched. Everything the scan could reach a cluster
# through: sockets, HTTP clients, urllib. A connect to a
# unix-socket path is this machine's own pty-sessions service, the one thing the scan
# is meant to ask, so it passes through; any other address is a dial.
_NO_DIAL_SITECUSTOMIZE = r"""
import atexit, json, socket, urllib.request

dialed = []


def refuse(name):
    def _refused(*args, **kwargs):
        dialed.append(name)
        raise RuntimeError(name + " was called")

    return _refused


def local_only(dotted, original):
    def _guarded(self, address, *args, **kwargs):
        if isinstance(address, str):
            return original(self, address, *args, **kwargs)
        dialed.append(dotted)
        raise RuntimeError(dotted + " was called")

    return _guarded


def patch(dotted):
    path, attr = dotted.rsplit(".", 1)
    try:
        obj = __import__(path.split(".")[0])
        for part in path.split(".")[1:]:
            obj = getattr(obj, part)
    except (ImportError, AttributeError):
        return
    if dotted in ("socket.socket.connect", "socket.socket.connect_ex"):
        setattr(obj, attr, local_only(dotted, getattr(obj, attr)))
    else:
        setattr(obj, attr, refuse(dotted))


for dotted in (
    "socket.socket.connect",
    "socket.socket.connect_ex",
    "socket.create_connection",
    "urllib.request.urlopen",
    "httpx.Client.send",
    "httpx.AsyncClient.send",
    "requests.Session.send",
):
    patch(dotted)

atexit.register(lambda: print("DIALED:" + json.dumps(dialed), flush=True))
"""


def _tree_state(home: Path) -> list[tuple[str, int, int, int]]:
    """Every entry under `home` (and `home` itself) with its mode, mtime and size."""
    entries = [home, *sorted(home.rglob("*"))]
    return [
        (
            str(entry.relative_to(home)),
            entry.stat().st_mode,
            entry.stat().st_mtime_ns,
            entry.stat().st_size,
        )
        for entry in entries
    ]


def test_the_guard_reads_the_real_home_and_dials_and_writes_nothing(
    tmp_path: Path, short_tmp: Path
) -> None:
    """The guard finds a live session anchor by asking the host home's own pty-sessions
    service, so it must read the real home (no scratch home): the service is the only
    place a PTY shell's cwd is written down. It is also the one tool a developer runs
    straight from a checkout on a host that runs a cluster, so it must stay read-only:
    no gateway or database dial, and nothing created, repaired or chmodded under the
    home. Nothing names the host home here, so it is the account's `~/.meiva/host`.
    The home is deliberately not owner-only and holds an unreadable `.env`
    naming a database; any attempt to open the home as the owner's (`ensure_private_dir`)
    or to boot the cluster config from it changes or breaks something."""
    script = (
        Path(__file__).resolve().parents[2] / "scripts" / "host_ops" / "check_worktree_remove.py"
    )
    user_home = short_tmp / "user"  # short: the fake service's socket stays in this home
    home = user_home / ".meiva"
    host_home = home / "host"
    (host_home / "run").mkdir(parents=True)
    target = tmp_path / "worktrees" / "wt-under-test"
    target.mkdir(parents=True)
    service = FakePtyService(service_socket(host_home), [_session_row(target)])
    env_file = home / ".env"
    env_file.write_text(
        "MEIVA_DB_URL=postgresql://meiva@127.0.0.1:1/meiva\nMEIVA_CLUSTER_SECRET=canary\n"
    )
    env_file.chmod(0)
    home.chmod(0o755)
    before = _tree_state(home)
    site_dir = tmp_path / "no-dial"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(_NO_DIAL_SITECUSTOMIZE)
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEIVA_")}
    pythonpath = env.get("PYTHONPATH")
    env.update(
        MEIVA_HOME=str(home),
        HOME=str(user_home),
        PYTHONPATH=f"{site_dir}{os.pathsep}{pythonpath}" if pythonpath else str(site_dir),
    )
    try:
        result = subprocess.run(  # noqa: S603 - test-owned interpreter and fixture paths
            [sys.executable, str(script), str(target)],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )
        after = _tree_state(home)
    finally:
        env_file.chmod(0o600)
        service.close()
    assert result.returncode == 1, result.stdout + result.stderr
    [dialed] = [ln for ln in result.stdout.splitlines() if ln.startswith("DIALED:")]
    assert json.loads(dialed.removeprefix("DIALED:")) == []
    assert "pty session '1'" in result.stdout  # the real home's service was asked
    assert after == before
