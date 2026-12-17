"""Tests for ``base.sessions.backend.PosixProcSessionBackend`` — the native
POSIX backend wrapping ``base.sessions.posixproc``, migration target for service
sessions.

Most of these spawn REAL child processes (the double-fork reparent path is the
whole point of the supervisor), so they are POSIX-only and use the ``unit_home``
fixture to keep records/logs under a tmp $MEIVA_HOME — the same shape as
base/sessions/tests/test_posixproc.py. Command-shape tests monkeypatch the supervisor
instead.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from base.clock import SYSTEM_TIMERS
from base.sessions import posixproc
from base.sessions.backend import PosixProcSessionBackend, PtySessionBackend, get_shell_backend
from base.sessions.protocol import SessionBackend
from base.sessions.tests.poll_until import poll_until

# A long-lived child that outlives the test body; each test kills it explicitly.
_SLEEP = "/bin/sleep 300"


def _backend(home: Path) -> PosixProcSessionBackend:
    return PosixProcSessionBackend(SYSTEM_TIMERS, home)


def _pid(name: str, home: Path) -> int:
    """The recorded pid for a live session (asserts the record exists)."""
    rec = posixproc.read_record(name, home=home)
    assert rec is not None
    return rec.pid


def test_new_session_login_shell_wraps(unit_home: Path) -> None:
    """login_shell=True (the default) builds the bash -lc / cd / venv shape,
    while the env rides a real dict — no 0600 sourced-file prefix, no secret
    on any argv."""
    del unit_home
    cmd = PosixProcSessionBackend.format_command(
        ".venv/bin/python -m gateway",
        Path("/repo"),
        login_shell=True,
        exec_cmd=True,
    )
    # bash -lc wrapper, legacy-style: cd + venv re-activation inside the command
    argv = shlex.split(cmd)
    # Two execs, one per shell layer, so neither survives to swallow the
    # graceful-stop SIGTERM. The outer one is what collapses the supervisor's
    # own `/bin/sh -c` (dash does not exec into a lone command by itself, so
    # without it every Linux host records that `sh` instead of the daemon).
    assert argv[:3] == ["exec", "bash", "-lc"]
    inner = argv[3]
    assert inner.startswith("cd /repo && ")
    assert "export VIRTUAL_ENV=" in inner
    assert "export PATH=" in inner
    # The inner one hands the login shell's pid to the daemon itself.
    assert inner.endswith("exec .venv/bin/python -m gateway")
    # ... and NOT the legacy env-load prefix (set -a; . <file>; rm -f)
    assert "set -a" not in cmd
    assert "rm -f " not in cmd


def test_new_session_no_login_shell_passthrough() -> None:
    """Without login_shell the command is handed through unchanged — the
    caller owns PATH/venv semantics, same as the legacy backend's no-login path."""
    cmd = PosixProcSessionBackend.format_command(
        "mycmd --flag",
        Path("/repo"),
        login_shell=False,
        exec_cmd=True,
    )
    assert cmd == "mycmd --flag"


def test_the_backend_keeps_its_sessions_under_the_home_it_was_built_with(
    unit_home: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other-home"
    other.mkdir()
    backend = _backend(other)
    name = "meiva-test-posixbe-home"
    assert backend.new_session(name, _SLEEP, other, env=dict(os.environ)) is True
    try:
        assert posixproc.record_path(name, home=other).is_file()
        assert backend.session_log_path(name) == other / "logs" / f"{name}.out.log"
        assert backend.has_session(name) is True
        assert backend.list_sessions("meiva-test-posixbe-") == [name]
        assert backend.session_started_at(name) is not None
        elsewhere = _backend(unit_home)
        assert elsewhere.has_session(name) is False
        assert elsewhere.list_sessions("meiva-test-posixbe-") == []
        assert elsewhere.session_started_at(name) is None
        assert backend.graceful_signal(name) is True
        assert elsewhere.graceful_signal(name) is False
    finally:
        assert backend.kill_session(name, graceful=False)[0] is True
    assert not posixproc.record_path(name, home=other).exists()


def test_posix_backend_keeps_its_own_log_file(unit_home: Path) -> None:
    """The native supervisor owns a session log file (liveness consumers can
    watch it); the abstract default answers None — a backend without a file."""
    from base.sessions.protocol import SessionBackend

    posix_be = _backend(unit_home)
    assert posix_be.session_log_path("meiva-x") is not None
    assert SessionBackend.session_log_path(posix_be, "meiva-x") is None


# ---------------------------------------------------------------------------
# Spawn / kill lifecycle — real processes through the backend
# ---------------------------------------------------------------------------


def test_spawn_and_kill_idempotent(unit_home: Path) -> None:
    """new_session twice on a live name is a no-op (same pid); kill confirms
    the session gone; a second kill is a noop."""
    backend = _backend(unit_home)
    name = "meiva-test-posixbe-1"
    assert backend.new_session(name, _SLEEP, unit_home, env=dict(os.environ)) is True  # pyright: ignore[reportUnknownArgumentType]
    try:
        first_pid = _pid(name, unit_home)
        assert backend.has_session(name) is True
        assert backend.new_session(name, _SLEEP, unit_home, env=dict(os.environ)) is True  # pyright: ignore[reportUnknownArgumentType]
        assert _pid(name, unit_home) == first_pid  # not relaunched

        ok, mode = backend.kill_session(name, graceful=False)
        assert ok is True and mode == "forced"
        assert backend.has_session(name) is False
        assert not posixproc.record_path(name, home=unit_home).exists()

        ok, mode = backend.kill_session(name, graceful=False)
        assert ok is True and mode == "noop"
    finally:
        backend.kill_session(name, graceful=False)


def test_kill_session_accepts_expected_for_interface_parity(unit_home: Path) -> None:
    """kill_session takes the `expected` kwarg callers pass on rollout/stop
    paths (the ABC requires it) and ignores it — the native supervisor has no
    force-kill escalation to quieten."""
    ok, mode = _backend(unit_home).kill_session("meiva-test-posixbe-ghost", expected=True)
    assert ok is True and mode == "noop"


def test_tree_kill_leaves_no_orphans(unit_home: Path) -> None:
    """A force kill takes down the session's own descendants too, not just the
    top process — the tree kill the legacy SIGKILL escalation used to provide."""
    script = unit_home / "spawn_child.py"
    script.write_text(  # pyright: ignore[reportUnknownMemberType]
        "import subprocess, time\nsubprocess.Popen(['sleep', '300'])\ntime.sleep(300)\n"
    )
    name = "meiva-test-posixbe-tree"
    cmd = f"{sys.executable} {shlex.quote(str(script))}"  # pyright: ignore[reportUnknownArgumentType]
    backend = _backend(unit_home)
    assert backend.new_session(name, cmd, unit_home, env=dict(os.environ)) is True  # pyright: ignore[reportUnknownArgumentType]
    parent_pid = _pid(name, unit_home)

    # Find the `sleep` descendant in ONE snapshot, capturing its pid inside the
    # poll. The login shell forks short-lived rc children on the way up, so
    # "children() is non-empty" and a later children()[0] are different
    # snapshots — the transient child can be gone in between (an empty list →
    # IndexError, seen on CI). The sleep is a grandchild (bash → python →
    # sleep), so search recursively for the process we actually spawned.
    sleep_pids: list[int] = []

    def _find_sleep() -> bool:
        try:
            descendants = psutil.Process(parent_pid).children(recursive=True)
        except psutil.NoSuchProcess:
            return False
        for proc in descendants:
            try:
                if proc.name() == "sleep":
                    sleep_pids.append(proc.pid)
                    return True
            except psutil.NoSuchProcess:
                continue  # exited between listing and name() — keep looking
        return False

    poll_until(_find_sleep, what="spawned sleep descendant appears")
    child_pid = sleep_pids[-1]

    ok, mode = backend.kill_session(name, graceful=False)
    assert ok is True and mode == "forced"
    poll_until(
        lambda: (not psutil.pid_exists(parent_pid), psutil.pid_exists(parent_pid)),
        what="tree-killed parent process exits",
    )
    poll_until(
        lambda: (not psutil.pid_exists(child_pid), psutil.pid_exists(child_pid)),
        what="tree-killed sleep descendant exits",
    )


def test_pid_reuse_protection(unit_home: Path) -> None:
    """A record whose pid now belongs to a DIFFERENT process (stale
    create_time) is not a live session — the liveness check defeats pid
    recycling by the OS."""
    backend = _backend(unit_home)
    name = "meiva-test-posixbe-pidreuse"
    # An unrelated long-lived process we control, standing in for the recycled pid.
    proc = subprocess.Popen(["/bin/sleep", "300"])
    try:
        # Forge a record claiming that pid with a create_time from the distant past.
        rec = posixproc.SessionRecord(
            pid=proc.pid,
            create_time=1.0,
            cmd="sleep",
            cwd=str(unit_home),  # pyright: ignore[reportUnknownArgumentType]
            started_at=1.0,
        )
        rec.write(posixproc.record_path(name, home=unit_home))
        assert backend.has_session(name) is False
        assert name not in backend.list_sessions(prefix="meiva-test-posixbe-")
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_session_record_reclaimed(unit_home: Path) -> None:
    backend = _backend(unit_home)
    name = "meiva-test-posixbe-reclaim"
    # meiva:note
    # Reclamation needs an empty group, not just an exited leader. A login
    # shell can leave startup children alive; use one execed fixture process.
    command = "exec " + _SLEEP
    assert (
        backend.new_session(name, command, unit_home, env=dict(os.environ), login_shell=False)
        is True
    )  # pyright: ignore[reportUnknownArgumentType]
    try:
        pid = _pid(name, unit_home)
        poll_until(
            lambda: psutil.Process(pid).exe() == os.path.realpath("/bin/sleep"),
            what="reclaim fixture has execed sleep",
        )
        proc = psutil.Process(pid)
        proc.kill()
        _ = proc.wait(timeout=5)
        assert posixproc.record_path(name, home=unit_home).exists()
        assert backend.list_sessions(prefix="meiva-test-posixbe-") == []
        assert not posixproc.record_path(name, home=unit_home).exists()
    finally:
        _ = backend.kill_session(name, graceful=False)


# ---------------------------------------------------------------------------
# login_shell PATH semantics — real login shell vs bare sh
# ---------------------------------------------------------------------------


def test_login_shell_rebuilds_path_with_venv_prefix(unit_home: Path) -> None:
    """With login_shell=True the command runs under bash -lc: the login
    profile rebuilds PATH (the forwarded PATH is NOT authoritative), and the
    venv bin dir is re-added inside the command — the exact PATH/venv semantics
    the legacy path provided."""
    backend = _backend(unit_home)
    out = unit_home / "path-login.txt"
    out.unlink(missing_ok=True)  # pyright: ignore[reportUnknownMemberType]
    env = dict(os.environ)
    # A marker prefix on a still-working PATH: the login profile must DROP the
    # forwarded prefix (it rebuilds PATH from scratch) while bash stays findable.
    env["PATH"] = "/custom-only/bin:" + os.environ["PATH"]
    name = "meiva-test-posixbe-path1"
    # Write via tmp + rename: `>` creates the file empty before echo fills it,
    # so a bare redirect lets poll_until(out.exists) observe an empty window.
    tmp = out.with_suffix(".tmp")  # pyright: ignore[reportUnknownMemberType]
    cmd = f'echo "$PATH" > {shlex.quote(str(tmp))} && exec /bin/mv {shlex.quote(str(tmp))} {shlex.quote(str(out))}'  # pyright: ignore[reportUnknownArgumentType]
    assert backend.new_session(name, cmd, unit_home, env=env) is True  # pyright: ignore[reportUnknownArgumentType]
    try:
        poll_until(
            out.exists,  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
            what="login-shell PATH output appears",
        )
        path = out.read_text().strip()  # pyright: ignore[reportUnknownMemberType]
        # the venv was re-activated after the profile ran
        assert ".venv/bin" in path, f"venv bin missing from login-shell PATH: {path!r}"
        # the login profile actually ran (path_helper / /etc/profile dirs)
        assert "/usr/bin" in path, f"login profile dirs missing from PATH: {path!r}"
        # the forwarded marker prefix was dropped — the profile rebuilt PATH
        assert not path.startswith("/custom-only/bin"), f"forwarded PATH survived: {path!r}"  # pyright: ignore[reportUnknownMemberType]
    finally:
        backend.kill_session(name, graceful=False)


def test_no_login_shell_preserves_env_path_exactly(unit_home: Path) -> None:
    """With login_shell=False the command runs through plain sh -c with the
    caller's env authoritative — no profile sourcing, no PATH rewrite."""
    backend = _backend(unit_home)
    out = unit_home / "path-nologin.txt"
    out.unlink(missing_ok=True)  # pyright: ignore[reportUnknownMemberType]
    env = dict(os.environ)
    env["PATH"] = "/custom-only/bin"
    name = "meiva-test-posixbe-path2"
    # tmp + rename for the same empty-window reason as the login-shell test
    tmp = out.with_suffix(".tmp")  # pyright: ignore[reportUnknownMemberType]
    cmd = f'echo "$PATH" > {shlex.quote(str(tmp))} && exec /bin/mv {shlex.quote(str(tmp))} {shlex.quote(str(out))}'  # pyright: ignore[reportUnknownArgumentType]
    assert (
        backend.new_session(
            name,
            cmd,
            unit_home,  # pyright: ignore[reportUnknownArgumentType]
            env=env,
            login_shell=False,
        )
        is True
    )
    try:
        poll_until(
            out.exists,  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
            what="no-login-shell PATH output appears",
        )
        assert out.read_text().strip() == "/custom-only/bin"  # pyright: ignore[reportUnknownMemberType]
    finally:
        backend.kill_session(name, graceful=False)


# ---------------------------------------------------------------------------
# Interface surface
# ---------------------------------------------------------------------------


def test_send_keys_and_capture_pane_raise(unit_home: Path) -> None:
    """No PTY: the interactive methods raise."""
    backend = _backend(unit_home)
    with pytest.raises(NotImplementedError):
        backend.send_keys("s", "C-c")
    with pytest.raises(NotImplementedError):
        backend.capture_pane("s")


def test_backend_is_a_session_backend(unit_home: Path) -> None:
    assert isinstance(_backend(unit_home), SessionBackend)


def test_has_session_false_for_unknown(unit_home: Path) -> None:
    assert _backend(unit_home).has_session("meiva-test-posixbe-unknown") is False


def test_get_shell_backend_returns_pty_backend(tmp_path: Path) -> None:
    """get_shell_backend() is the PTY backend for agent shells/watchers —
    the self-hosted PTY supervisor —
    distinct from the get_backend() one (service sessions
    live on the native backend; interactive shells on the PTY one)."""
    from base.config.domains.services.settings import ServiceSettings
    from base.sessions.backend import get_backend

    shell = get_shell_backend(home=tmp_path)
    assert isinstance(shell, PtySessionBackend)
    assert isinstance(shell, SessionBackend)
    assert not isinstance(
        get_backend(
            timers=SYSTEM_TIMERS, home=tmp_path, services=ServiceSettings.from_environment({})
        ),
        PtySessionBackend,
    )
