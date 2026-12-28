"""`PtySession` in isolation: the teardown claim, the transcript cap and the kill verdict.

No service and no login shell: a pipe stands in for the master, so these pin what a
running service cannot show directly (a member the caller may not signal needs a
simulated refusal, which only works inside the test process).
"""

from __future__ import annotations

import asyncio
import os
import pty
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import TypeGuard, cast
from unittest.mock import MagicMock

import psutil
import pytest
from pydantic import TypeAdapter

from base.clock import SYSTEM_TIMERS
from base.host.boundary.untyped import object_of
from base.host.env.process_lifecycle import WORKLOAD_NICE
from base.host.env.processes import ProcessHomes, PtyStop, pty_stop_plan
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.native_process.tests.fake_process_control import FakeProcessControl
from base.paths import meiva_home
from meiva.support.sessions.pty import client, protocol
from meiva.support.sessions.record import SessionRecord
from meiva_meta_harness.pty_sessions import session as session_module
from meiva_meta_harness.pty_sessions.service import PtyService
from meiva_meta_harness.pty_sessions.session import PtySession
from meiva_meta_harness.pty_sessions.tests.pty_service import service_socket

MakeSession = Callable[[str, int], PtySession]
_TTY_LEADER = Path(__file__).with_name("child_tty_leader.py")
_SHELL_WITH_JOB = Path(__file__).with_name("child_shell_with_job.py")
_FORK_NICE_CHILD = Path(__file__).with_name("child_fork_nice.py")
_NICE_REPORT = TypeAdapter(dict[str, int])
# meiva:note
# A descriptor number no process holds, so closing it fails the way a vanished descriptor does.
_UNOPENED_FD = 1_000_000


@pytest.fixture
def make_session(tmp_path: Path) -> Iterator[MakeSession]:
    """A factory of sessions on a pipe master; every fd is closed afterwards."""
    sessions: list[PtySession] = []

    def make(name: str, log_cap: int) -> PtySession:
        read_end, write_end = os.pipe()
        os.close(write_end)
        record = SessionRecord(pid=os.getpid(), create_time=0.0, cmd="", cwd="", started_at=0.0)
        session = PtySession(
            name,
            os.getpid(),
            read_end,
            120,
            40,
            record,
            tmp_path / f"{name}.out.log",
            log_cap=log_cap,
        )
        sessions.append(session)
        return session

    yield make
    for session in sessions:
        os.close(session.master_fd)
        os.close(session._log_fd)


def test_begin_finish_has_single_winner(make_session: MakeSession) -> None:
    """Concurrent teardown claims must have exactly one winner: a double
    winner would double-close the master fd."""
    session = make_session("meiva-test-win-1", 1024)
    results: list[bool] = []
    threads = [
        threading.Thread(target=lambda: results.append(session.begin_finish())) for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1, results
    assert session.dead
    assert not session.begin_finish(), "later claims must lose"


def test_transcript_log_is_capped(make_session: MakeSession, tmp_path: Path) -> None:
    """The byte transcript stops growing at the per-session cap: past the cap
    the service keeps the session but stops appending."""
    session = make_session("meiva-test-logcap-1", 200)
    log_file = tmp_path / "meiva-test-logcap-1.out.log"
    header = log_file.read_bytes()
    assert header.startswith(b"--- meiva session meiva-test-logcap-1 start=")
    assert header.endswith(f" pid={session.pid} ---\n".encode())
    assert session._log_written == len(header)
    session.log_write(b"a" * 60)
    session.log_write(b"b" * 200)
    assert len(log_file.read_bytes()) == 200
    assert log_file.read_bytes() == header + b"a" * 60 + b"b" * (140 - len(header))
    session.log_write(b"c" * 50)
    assert session._log_written == 200
    assert len(log_file.read_bytes()) == 200, "log must not grow past the cap"


def test_a_rotated_transcript_starts_with_what_came_after_the_rotation(
    make_session: MakeSession, tmp_path: Path
) -> None:
    session = make_session("meiva-test-rotate-1", 1024)
    session.log_write(b"before the rotation")
    os.truncate(tmp_path / "meiva-test-rotate-1.out.log", 0)  # `meiva logs rotate`, after its copy
    session.log_write(b"after it")
    assert (tmp_path / "meiva-test-rotate-1.out.log").read_bytes() == b"after it"


def test_a_transcript_write_failure_is_reported_not_swallowed(
    make_session: MakeSession, tmp_path: Path, loguru_records: LogRecords
) -> None:
    session = make_session("meiva-test-logfail-1", 1024)
    read_only = os.open(tmp_path / "read-only", os.O_CREAT | os.O_RDONLY)
    os.close(session._log_fd)
    session._log_fd = read_only

    session.log_write(b"dropped")

    [extra] = loguru_records.extras(event="pty_transcript", level="WARNING")
    assert len(loguru_records.extras(event="pty_transcript")) == 1
    assert extra["name"] == "meiva-test-logfail-1"
    assert extra["n"] == 1
    assert session._log_write_failures == 1


# meiva:note
# Point a session at a real process: its pid and recorded birth are that process's own.
def _adopt(session: PtySession, process_id: int) -> PtySession:
    identity = OwnedProcess.capture(psutil.Process(process_id))
    session.pid = identity.pid
    session.record = replace(
        session.record,
        pid=identity.pid,
        create_time=identity.birth,
        starttime=identity.starttime,
    )
    return session


@pytest.fixture
def live_session(make_session: MakeSession) -> Iterator[MakeSession]:
    children: list[subprocess.Popen[bytes]] = []

    def make(name: str, log_cap: int) -> PtySession:
        child = subprocess.Popen(["sleep", "300"], start_new_session=True)
        children.append(child)
        return _adopt(make_session(name, log_cap), child.pid)

    try:
        yield make
    finally:
        for child in children:
            child.kill()
            child.wait(timeout=10)


ShellWithJob = Callable[[str], tuple[PtySession, int]]


# meiva:note
# The fixed test-owned script is started in a session of its own; the test reads its stdout.
@pytest.fixture
def shell_with_job(make_session: MakeSession) -> Iterator[ShellWithJob]:
    shells: list[subprocess.Popen[str]] = []

    def make(name: str) -> tuple[PtySession, int]:
        # meiva:note
        # The command is a fixed argv of the interpreter and an in-repo script: no shell, no user input.
        shell = subprocess.Popen(  # noqa: S603
            [sys.executable, str(_SHELL_WITH_JOB)],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        shells.append(shell)
        assert shell.stdout is not None
        job_pid_line = object_of(shell.stdout.readline)
        assert isinstance(job_pid_line, str)
        job_pid = int(job_pid_line)
        return _adopt(make_session(name, 1024), shell.pid), job_pid

    try:
        yield make
    finally:
        for shell in shells:
            os.killpg(shell.pid, signal.SIGKILL)
            shell.wait(timeout=10)


TtySession = Callable[[str], tuple[PtySession, int]]


# meiva:note
# The fixed test-owned script is started in a session of its own; the test reads its stdout.
@pytest.fixture
def tty_session(tmp_path: Path) -> Iterator[TtySession]:
    """A session whose master is a real pty with a foreground group led by another process."""
    processes: list[subprocess.Popen[str] | subprocess.Popen[bytes]] = []
    sessions: list[PtySession] = []

    def make(name: str) -> tuple[PtySession, int]:
        master, slave = pty.openpty()
        # meiva:note
        # The command is a fixed argv of the interpreter and an in-repo script: no shell, no user input.
        leader = subprocess.Popen(  # noqa: S603
            [sys.executable, str(_TTY_LEADER), str(slave)],
            pass_fds=(slave,),
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        processes.append(leader)
        os.close(slave)
        assert leader.stdout is not None
        assert leader.stdout.readline() == "ready\n"
        shell = subprocess.Popen(["sleep", "300"], start_new_session=True)
        processes.append(shell)
        record = SessionRecord(pid=shell.pid, create_time=0.0, cmd="", cwd="", started_at=0.0)
        session = PtySession(name, shell.pid, master, 120, 40, record, tmp_path / f"{name}.out.log")
        sessions.append(session)
        return _adopt(session, shell.pid), leader.pid

    try:
        yield make
    finally:
        for process in processes:
            process.kill()
            process.wait(timeout=10)
        for session in sessions:
            os.close(session.master_fd)
            os.close(session._log_fd)


def test_a_concrete_group_signal_error_is_not_a_success(live_session: MakeSession) -> None:
    session = live_session("meiva-test-denied", 1024)
    control = FakeProcessControl(groups={session.pid: session.pid, os.getpid(): os.getpgrp()})
    control.refuse(session.pid, PermissionError("known group signal denied"))
    with pytest.raises(PermissionError, match="known group signal denied"):
        session_module.kill_session(
            session,
            graceful=False,
            interrupted=True,
            process_control=control,
            own_pid=os.getpid(),
            timers=SYSTEM_TIMERS,
        )


def test_a_live_shell_cannot_be_reported_closed(live_session: MakeSession) -> None:
    session = live_session("meiva-test-live", 1024)
    control = FakeProcessControl(groups={session.pid: session.pid, os.getpid(): os.getpgrp()})
    with pytest.raises(RuntimeError, match="shell survived"):
        session_module.kill_session(
            session,
            graceful=False,
            interrupted=False,
            process_control=control,
            own_pid=os.getpid(),
            timers=SYSTEM_TIMERS,
        )


def test_unknown_foreground_is_interrupted_without_touching_the_shells_jobs(
    shell_with_job: ShellWithJob, loguru_records: LogRecords
) -> None:
    session, job_pid = shell_with_job("meiva-test-unknown")
    # meiva:note
    # An earlier observation must not survive an unknown foreground.
    session.known_groups = (session.shell,)

    assert session.capture_foreground() is True

    assert session.known_groups == ()
    assert any(
        "foreground target unknown" in message for message in loguru_records.messages("WARNING")
    )
    assert psutil.Process(job_pid).status() != psutil.STATUS_STOPPED


def test_foreground_in_another_session_is_not_adopted(tty_session: TtySession) -> None:
    session, leader_pid = tty_session("meiva-test-wrong-session")
    assert os.tcgetpgrp(session.master_fd) == leader_pid, "the terminal's foreground group"

    assert session.capture_foreground() is True

    assert session.known_groups == ()


def test_the_first_capture_of_a_shell_that_never_stops_printing_returns(
    make_session: MakeSession,
) -> None:
    session = make_session("meiva-test-flood", 1024)
    session.feed(b"what was there before\r\n" * 10_000)
    capture = threading.Thread(target=session.screen, daemon=True)
    capture.start()
    deadline = time.monotonic() + 20
    while capture.is_alive() and time.monotonic() < deadline:
        session.feed(b"streaming output\r\n" * 1_000)

    assert not capture.is_alive(), "the replay never catches up with the shell"
    assert "streaming output" in session.screen().render(5)


def test_a_resize_during_the_first_capture_is_not_lost(tty_session: TtySession) -> None:
    session, _ = tty_session("meiva-test-resize-build")
    session.feed(b"0123456789\r\n" * 30_000)
    capture = threading.Thread(target=session.screen)
    capture.start()
    deadline = time.monotonic() + 10
    while session._ring and time.monotonic() < deadline:
        time.sleep(0.001)  # until the replay has taken the output

    session.resize(60, 20)
    capture.join(30)

    assert len(session.screen().render(scrollback=False).split("\n")) == 20


def test_master_close_failure_is_visible_after_the_teardown_claim(
    make_session: MakeSession,
) -> None:
    session = make_session("meiva-test-close-error", 1024)
    master = session.master_fd
    session.master_fd = _UNOPENED_FD

    with pytest.raises(OSError):
        session_module.finish(session, lambda _session: None, timers=SYSTEM_TIMERS)
    with pytest.raises(OSError):
        session.wait_dead(0)
    session.master_fd = master
    # finish already closed the transcript; keep the factory cleanup valid.
    session._log_fd = os.open(os.devnull, os.O_WRONLY)


def test_a_failed_callback_and_a_failed_close_keep_the_first_failure_and_log_the_second(
    make_session: MakeSession, loguru_records: LogRecords
) -> None:
    session = make_session("meiva-test-two-failures", 1024)
    transcript = session._log_fd
    session._log_fd = _UNOPENED_FD

    def failed_callback(_session: PtySession) -> None:
        raise RuntimeError("callback failed")

    with pytest.raises(RuntimeError, match="callback failed"):
        session_module.finish(session, failed_callback, timers=SYSTEM_TIMERS)

    with pytest.raises(OSError):
        os.fstat(session.master_fd)
    with pytest.raises(RuntimeError, match="callback failed"):
        session.wait_dead(0)
    assert any(
        "additional teardown failure" in message for message in loguru_records.messages("WARNING")
    )
    session.master_fd = os.open(os.devnull, os.O_RDONLY)
    session._log_fd = transcript


def test_closure_error_clears_the_closing_state(live_session: MakeSession) -> None:
    session = live_session("meiva-test-closure-error", 1024)
    control = FakeProcessControl(groups={session.pid: session.pid, os.getpid(): os.getpgrp()})
    control.refuse(session.pid, PermissionError("group signal denied"))
    refusing = PtyService(
        home=meiva_home(),
        base_environ=dict(os.environ),
        homes=ProcessHomes(meiva_home(), meiva_home(), meiva_home()),
        process_control=control,
        now=float,
        timers=SYSTEM_TIMERS,
        pid=os.getpid(),
    )
    refusing._sessions[session.name] = session

    with pytest.raises(PermissionError, match="group signal denied"):
        refusing.close_everything(
            plan=replace(pty_stop_plan(PtyStop.SERVICE), grace_s=0, kill_wait_s=0)
        )

    assert refusing._closing is False


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


# meiva:note
# A listener on the service's socket that answers every request with one kill verdict.
class _KillAnswerService:
    def __init__(self, home: Path) -> None:
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(service_socket(home)))
        self._server.listen(1)
        self._thread = threading.Thread(target=self._answer_once, daemon=True)
        self._thread.start()

    def _answer_once(self) -> None:
        accepted = object_of(self._server.accept)
        assert (
            _is_object_tuple(accepted)
            and len(accepted) >= 1
            and isinstance(accepted[0], socket.socket)
        )
        conn = accepted[0]
        with conn:
            line = protocol.read_line(conn)
            assert line is not None
            request = protocol.decode_object(line)
            assert request["method"] == "kill"
            verdict = {"mode": "forced", "interrupted": True, "survivors": [4242]}
            conn.sendall(protocol.encode(protocol.ok(request["id"], verdict)))

    def close(self) -> None:
        self._thread.join(timeout=5)
        self._server.close()


def test_the_client_reads_survivors_from_a_kill_answer(unit_home: Path) -> None:
    """A finished but interrupted kill reaches the caller as a verdict, survivors named."""
    (unit_home / "run").mkdir(exist_ok=True)
    service = _KillAnswerService(unit_home)
    try:
        verdict = client.kill(
            "meiva-test-race-2", graceful=False, socket_path=service_socket(unit_home)
        )
    finally:
        service.close()

    assert verdict == client.KillVerdict("forced", True, (4242,))


# meiva:note
# A session's transcript is opened under the logs of the home the service was given: this process's
# own home gets nothing, the service's home gets the file. The service's loop is a stand-in that
# takes the session's attach and never runs it.
def test_a_session_transcript_is_opened_in_the_logs_of_the_service_home(tmp_path: Path) -> None:
    served_home = tmp_path / "served-home"
    served_home.mkdir()
    service = PtyService(
        home=served_home,
        base_environ=dict(os.environ),
        homes=ProcessHomes(meiva_home(), meiva_home(), meiva_home()),
        process_control=SYSTEM_PROCESS_CONTROL,
        now=time.time,
        timers=SYSTEM_TIMERS,
        pid=os.getpid(),
    )
    service._loop = cast(asyncio.AbstractEventLoop, MagicMock())

    created = service._spawn("meiva-test-home-1", str(tmp_path), dict(os.environ), None)
    try:
        assert (served_home / "logs" / "meiva-test-home-1.out.log").is_file()
        assert not (meiva_home() / "logs" / "meiva-test-home-1.out.log").exists()
    finally:
        os.kill(created.pid, signal.SIGKILL)
        session_module.finish(created, lambda _ended: None, timers=SYSTEM_TIMERS)


def test_fork_shell_lowers_child_priority_and_preserves_parent(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 — fixed interpreter and test child script
        [sys.executable, str(_FORK_NICE_CHILD), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    observed = _NICE_REPORT.validate_json(result.stdout)
    expected = max(observed["parent_before"], WORKLOAD_NICE)
    assert observed["shell_nice"] == expected
    assert observed["child_os_nice"] == expected
    assert observed["parent_after"] == observed["parent_before"]
