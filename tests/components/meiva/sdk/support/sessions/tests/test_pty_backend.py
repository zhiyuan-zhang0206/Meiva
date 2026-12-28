"""Tests for ``meiva.support.sessions.backend.PtySessionBackend`` -- the backend of agent
shells and watchers, a thin mapping over the pty-sessions service client.

Observable behavior runs against a real service (the `pty_service` fixture: a
subprocess under the test's home, real `bash -l -i` shells on real ptys): create,
idempotent create, typing, key presses, capture, kill verdicts, listing, launch
epochs, the transcript path, and that the creator's environment
travels in the request body rather than on an argv. The mapping of failures runs
without a healthy service: a home with no service (queries read as empty, `kill` is
a noop, mutating calls fail) and a wedged endpoint that accepts a connection and
never answers (the service dialed but did not respond).
"""

from __future__ import annotations

import contextlib
import socket
import threading
from collections.abc import Generator
from pathlib import Path

import psutil
import pytest

from base.paths.tests.homes import short_unit_home as short_unit_home
from meiva.support.sessions.backend import PtySessionBackend
from meiva.support.sessions.pty import client
from meiva.support.sessions.pty.client import PtyClientConfig
from meiva.support.sessions.pty.tests.job_wait import wait_for_job
from meiva_meta_harness.pty_sessions.tests.client.pty_shells import (
    gone,
    output_until,
    shell_process,
    type_line,
    wait_for,
)
from meiva_meta_harness.pty_sessions.tests.pty_service import PtyServiceProcess, service_socket
from meiva_meta_harness.pty_sessions.tests.pty_service import pty_service as pty_service

_NAME = "meiva-agent-1-shell-2"


def _backend(home: Path) -> PtySessionBackend:
    return PtySessionBackend(config=PtyClientConfig(socket_path=service_socket(home)), home=home)


def _new(
    name: str, cwd: Path, *, home: Path, cmd: str = "", env: dict[str, str] | None = None
) -> None:
    assert _backend(home).new_session(name, cmd, cwd, env={} if env is None else env)


@contextlib.contextmanager
def _wedged_service(home: Path) -> Generator[None]:
    """An endpoint at the service socket that accepts a connection and closes it
    unanswered: a service that was dialed and did not respond."""
    path = service_socket(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(8)

    def accept_and_drop() -> None:
        while True:
            try:
                accepted: tuple[socket.socket, object] = listener.accept()
                conn = accepted[0]
            except OSError:
                return
            conn.close()

    thread = threading.Thread(target=accept_and_drop, daemon=True)
    thread.start()
    try:
        yield
    finally:
        listener.close()
        thread.join(timeout=5)
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# A real service: create, type, capture, kill
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("pty_service")
def test_has_session_tracks_liveness(unit_home: Path) -> None:
    assert _backend(unit_home).service_available() is True
    assert _backend(unit_home).has_session(_NAME) is False
    _new(_NAME, unit_home, home=unit_home)
    assert _backend(unit_home).has_session(_NAME) is True
    _backend(unit_home).kill_session(_NAME)
    assert _backend(unit_home).has_session(_NAME) is False


@pytest.mark.usefixtures("pty_service")
def test_new_session_starts_a_login_shell_in_the_cwd(unit_home: Path) -> None:
    cwd = unit_home / "work"
    cwd.mkdir()
    _new(_NAME, cwd, home=unit_home)
    (info,) = client.list_sessions(socket_path=service_socket(unit_home))
    assert (info.name, info.cwd) == (_NAME, str(cwd))
    assert info.cmd.endswith("bash -l -i")
    # The forked child changes directory just before it execs the shell.
    assert wait_for(lambda: shell_process(unit_home, _NAME).cwd() == str(cwd.resolve()))


@pytest.mark.usefixtures("pty_service")
def test_new_session_submits_the_command_once_the_shell_is_ready(unit_home: Path) -> None:
    _new(_NAME, unit_home, cmd="echo initial-command-ran", home=unit_home)
    output_until(unit_home, _NAME, "initial-command-ran")


@pytest.mark.usefixtures("pty_service")
def test_new_session_is_idempotent_for_a_live_session(unit_home: Path) -> None:
    """A second create of a live name succeeds and leaves the shell untouched."""
    _new(_NAME, unit_home, home=unit_home)
    (first,) = client.list_sessions(socket_path=service_socket(unit_home))
    assert _backend(unit_home).new_session(_NAME, "", unit_home, env={}) is True
    (second,) = client.list_sessions(socket_path=service_socket(unit_home))
    assert second == first


def test_the_creator_env_reaches_the_shell_in_the_request_not_on_an_argv(
    pty_service: PtyServiceProcess, unit_home: Path
) -> None:
    canary = "argv-canary-0042"  # a sentinel to search argv for
    _new(_NAME, unit_home, env={"TERM": canary}, home=unit_home)
    type_line(unit_home, _NAME, "echo value=$TERM")
    output_until(unit_home, _NAME, f"value={canary}")
    service = psutil.Process(pty_service.pid)
    for process in [service, *service.children(recursive=True)]:
        with contextlib.suppress(psutil.NoSuchProcess):
            assert canary not in " ".join(process.cmdline()), process.cmdline()


def _comm(process: psutil.Process) -> str:
    try:
        return process.name()
    except psutil.NoSuchProcess:
        return ""


@pytest.mark.usefixtures("pty_service")
def test_send_keys_names_become_key_presses(unit_home: Path) -> None:
    _new(_NAME, unit_home, home=unit_home)
    type_line(unit_home, _NAME, "cat")
    # `cat` runs with the terminal in its default mode: C-c interrupts it, then the
    # shell takes the next line.
    shell = shell_process(unit_home, _NAME)
    # A forked child is not yet `cat` in the foreground (the interrupt would reach the
    # shell instead), so wait for the exec; and the interrupt flushes the terminal's
    # input queue, so type the next line only once `cat` is gone.
    assert wait_for(lambda: any(_comm(child) == "cat" for child in shell.children()))
    _backend(unit_home).send_keys(_NAME, "C-c")
    assert wait_for(lambda: not shell.children())
    _backend(unit_home).send(_NAME, "echo after-interrupt")
    _backend(unit_home).send_keys(_NAME, "Enter")
    output_until(unit_home, _NAME, "after-interrupt")


@pytest.mark.usefixtures("pty_service")
def test_capture_pane_reads_scrollback_by_default_and_the_screen_on_request(
    unit_home: Path,
) -> None:
    _new(_NAME, unit_home, home=unit_home)
    type_line(unit_home, _NAME, "echo first-line")
    output_until(unit_home, _NAME, "first-line")
    type_line(unit_home, _NAME, "seq 1 60")
    output_until(unit_home, _NAME, "60")
    assert "first-line" in _backend(unit_home).capture_pane(_NAME)
    assert "first-line" not in _backend(unit_home).capture_pane(_NAME, scrollback=False)
    tail = _backend(unit_home).capture_pane(_NAME, lines=5)
    assert len(tail.splitlines()) <= 5
    assert "60" in tail and "first-line" not in tail


@pytest.mark.usefixtures("pty_service")
def test_kill_session_force(unit_home: Path) -> None:
    _new(_NAME, unit_home, home=unit_home)
    shell = shell_process(unit_home, _NAME)
    assert _backend(unit_home).kill_session(_NAME, graceful=False) == (True, "forced")
    assert wait_for(lambda: gone(shell))
    assert not _backend(unit_home).has_session(_NAME)


@pytest.mark.usefixtures("pty_service")
def test_kill_session_graceful(unit_home: Path) -> None:
    _new(_NAME, unit_home, home=unit_home)
    ok, mode = _backend(unit_home).kill_session(_NAME, graceful=True, timeout=9.0, expected=True)
    assert ok is True
    assert mode in ("graceful", "forced")
    assert wait_for(lambda: not _backend(unit_home).has_session(_NAME))


@pytest.mark.usefixtures("pty_service")
def test_kill_session_of_an_absent_session_is_a_noop_success(unit_home: Path) -> None:
    """Idempotence: killing an absent session confirms it is gone."""
    assert _backend(unit_home).kill_session("ghost") == (True, "noop")
    assert _backend(unit_home).kill_session_with_verdict("ghost") == (True, "noop", False)


@pytest.mark.usefixtures("pty_service")
def test_kill_session_with_verdict_reports_whether_work_was_cut_short(unit_home: Path) -> None:
    """The verdict comes from the kill itself: an idle shell is not interrupted, a
    shell running a job is."""
    _new("meiva-test-idle-1", unit_home, home=unit_home)
    type_line(unit_home, "meiva-test-idle-1", "echo idle-ready")
    output_until(unit_home, "meiva-test-idle-1", "idle-ready")
    ok, mode, interrupted = _backend(unit_home).kill_session_with_verdict("meiva-test-idle-1")
    assert (ok, mode, interrupted) == (True, "forced", False)

    _new("meiva-test-busy-1", unit_home, home=unit_home)
    type_line(unit_home, "meiva-test-busy-1", "echo busy-ready")
    output_until(unit_home, "meiva-test-busy-1", "busy-ready")
    type_line(unit_home, "meiva-test-busy-1", "sleep 300")
    wait_for_job(shell_process(unit_home, "meiva-test-busy-1"), ["sleep", "300"])
    ok, mode, interrupted = _backend(unit_home).kill_session_with_verdict("meiva-test-busy-1")
    assert (ok, mode, interrupted) == (True, "forced", True)
    assert not _backend(unit_home).has_session("meiva-test-busy-1")


# ---------------------------------------------------------------------------
# list_sessions / launch epochs / transcript path
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("pty_service")
def test_list_sessions_is_sorted_and_filtered_by_prefix(unit_home: Path) -> None:
    for name in ("meiva-agent-1-shell-2", "meiva-agent-1-shell-1", "other-1"):
        _new(name, unit_home, home=unit_home)
    assert _backend(unit_home).list_sessions() == [
        "meiva-agent-1-shell-1",
        "meiva-agent-1-shell-2",
        "other-1",
    ]
    assert _backend(unit_home).list_sessions(prefix="meiva-agent-1") == [
        "meiva-agent-1-shell-1",
        "meiva-agent-1-shell-2",
    ]
    assert _backend(unit_home).list_sessions(prefix="nothing") == []


@pytest.mark.usefixtures("pty_service")
def test_started_ats_answers_every_name_from_the_service_epochs(unit_home: Path) -> None:
    """A live session maps to the epoch the service recorded, an absent one to None."""
    _new("meiva-agent-1-shell-1", unit_home, home=unit_home)
    (info,) = client.list_sessions(socket_path=service_socket(unit_home))
    epochs = _backend(unit_home).session_started_ats(
        ["meiva-agent-1-shell-1", "meiva-agent-1-shell-9"]
    )
    assert epochs == {"meiva-agent-1-shell-1": info.started_at, "meiva-agent-1-shell-9": None}
    assert info.started_at > 0
    assert _backend(unit_home).session_started_at("meiva-agent-1-shell-1") == info.started_at
    assert _backend(unit_home).session_started_at("meiva-agent-1-shell-9") is None
    assert _backend(unit_home).session_started_ats([]) == {}


@pytest.mark.usefixtures("pty_service")
def test_the_service_writes_a_transcript_per_session(unit_home: Path) -> None:
    """The service writes a byte transcript per session at $MEIVA_HOME/logs/<name>.out.log."""
    _new(_NAME, unit_home, home=unit_home)
    transcript = unit_home / "logs" / f"{_NAME}.out.log"
    type_line(unit_home, _NAME, "echo transcript-line")
    output_until(unit_home, _NAME, "transcript-line")
    assert wait_for(lambda: "transcript-line" in transcript.read_text(errors="replace"))


# ---------------------------------------------------------------------------
# Failure mapping
# ---------------------------------------------------------------------------


def test_a_home_without_a_service_holds_no_sessions(
    unit_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing is alive in a service that is not there: queries read as empty and `kill`
    as a noop; `new` fails as False with a warning, and `send`/`capture` raise."""
    backend = PtySessionBackend(
        config=PtyClientConfig(connect_wait_s=0.0, socket_path=service_socket(unit_home)),
        home=unit_home,
    )
    assert backend.service_available() is False
    assert backend.has_session(_NAME) is False
    assert backend.list_sessions() == []
    assert backend.list_sessions(prefix="meiva-agent-1") == []
    assert backend.session_started_ats([_NAME]) == {_NAME: None}
    assert backend.session_started_at(_NAME) is None
    assert backend.kill_session(_NAME) == (True, "noop")
    assert backend.kill_session_with_verdict(_NAME, graceful=True) == (True, "noop", False)

    assert backend.new_session(_NAME, "", unit_home, env={}) is False
    assert "no pty-sessions service is listening" in caplog.text
    with pytest.raises(RuntimeError, match=rf"pty send {_NAME!r} failed: no pty-sessions service"):
        backend.send(_NAME, "echo x")
    with pytest.raises(RuntimeError, match=rf"pty send_keys {_NAME!r} failed"):
        backend.send_keys(_NAME, "C-c")
    with pytest.raises(RuntimeError, match=rf"pty capture {_NAME!r} failed"):
        backend.capture_pane(_NAME)


def test_a_service_that_does_not_answer_fails_loudly_not_as_empty(
    unit_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A dialed service that never answers is not a service that holds nothing: the kill
    is NOT confirmed (and counts as interrupting), creation fails, typing raises."""
    backend = _backend(unit_home)
    with _wedged_service(unit_home):
        with pytest.raises(client.ServiceUnavailableError):
            backend.service_available()
        assert backend.kill_session(_NAME) == (False, "forced")
        assert backend.kill_session(_NAME, graceful=True) == (False, "graceful")
        assert backend.kill_session_with_verdict(_NAME) == (False, "forced", True)
        assert backend.kill_session_with_verdict(_NAME, graceful=True) == (False, "graceful", True)
        assert f"pty kill of {_NAME} failed" in caplog.text

        assert backend.new_session(_NAME, "", unit_home, env={}) is False
        assert f"pty session allocation failed for {_NAME}" in caplog.text
        with pytest.raises(RuntimeError, match=rf"pty send {_NAME!r} failed"):
            backend.send(_NAME, "echo x")
        with pytest.raises(RuntimeError, match=rf"pty capture {_NAME!r} failed"):
            backend.capture_pane(_NAME)


# ---------------------------------------------------------------------------
# interface alignment
# ---------------------------------------------------------------------------
