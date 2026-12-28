"""Orderings of requests, closures and teardowns that must not cost a session or a client."""

from __future__ import annotations

import asyncio
import base64
import os
import pty
import socket
import subprocess
import sys
import threading
import tty
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType

import psutil
import pytest

from base.clock import SYSTEM_TIMERS
from base.clock.tests.manual_timers import ManualTimers
from base.host.env.processes import PtyStop, pty_stop_plan
from base.native_process.ownership import OwnedProcess
from base.native_process.tests.fake_process_control import FakeProcessControl
from meiva.support.sessions.record import SessionRecord
from meiva_meta_harness.pty_sessions.session import PtySession, finish
from meiva_meta_harness.pty_sessions.tests.in_process import make_service, run_scenario, serving

_AT_ONCE = replace(pty_stop_plan(PtyStop.SERVICE), grace_s=0, kill_wait_s=0)


# meiva:note
# A session on a real pty whose slave the test holds open, as a background job of its shell would:
# its shell's death alone never reaches the master as an end of file.
@dataclass(frozen=True)
class HeldTerminal:
    session: PtySession
    slave: int
    shell: subprocess.Popen[bytes]


HoldTerminal = Callable[[str], HeldTerminal]


@pytest.fixture
def hold_terminal(tmp_path: Path) -> Iterator[HoldTerminal]:
    held: list[HeldTerminal] = []

    def hold(name: str) -> HeldTerminal:
        master, slave = pty.openpty()
        _ = tty.setraw(slave)
        shell = subprocess.Popen(["sleep", "300"], start_new_session=True)
        birth = OwnedProcess.capture(psutil.Process(shell.pid))
        record = SessionRecord(shell.pid, birth.birth, "", "", 0.0, birth.starttime)
        log = tmp_path / f"{name}.out.log"
        held.append(
            HeldTerminal(PtySession(name, shell.pid, master, 120, 40, record, log), slave, shell)
        )
        return held[-1]

    yield hold
    for terminal in held:
        terminal.shell.kill()
        _ = terminal.shell.wait(timeout=10)
        os.close(terminal.slave)
        if not terminal.session.dead:
            os.close(terminal.session.master_fd)
            os.close(terminal.session._log_fd)


# meiva:note
# The observer runs between any two calls of the service's start, so it sees the instant the socket
# appears however short the next step is: the first client to find the file must get through.
def test_a_socket_that_exists_accepts_a_client(unit_home: Path) -> None:
    path = unit_home / "pty.sock"
    first_dial: list[int] = []

    def observe(_frame: FrameType, _event: str, _arg: object) -> None:
        if not first_dial and path.exists():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                first_dial.append(probe.connect_ex(str(path)))

    async def start_and_stop() -> None:
        sys.setprofile(observe)
        try:
            async with serving(make_service(unit_home), path):
                pass
        finally:
            sys.setprofile(None)

    run_scenario(start_and_stop())

    assert first_dial == [0], f"a client found the socket and got {os.strerror(first_dial[0])}"


def test_a_closure_waits_for_the_allocation_already_admitted(unit_home: Path) -> None:
    allocating, go_on = threading.Event(), threading.Event()

    def now() -> float:
        allocating.set()
        assert go_on.wait(10)
        return 0.0

    service = make_service(unit_home, now=now)

    async def scenario() -> None:
        async with serving(service, unit_home / "pty.sock"):
            request: dict[str, object] = {"method": "new", "name": "late", "cwd": str(unit_home)}
            new = asyncio.create_task(asyncio.to_thread(service.handle, request))
            assert await asyncio.to_thread(allocating.wait, 10)
            closure = asyncio.create_task(
                asyncio.to_thread(service.close_everything, plan=replace(_AT_ONCE, kill_wait_s=10))
            )
            while not (service._closing or closure.done()):
                await asyncio.sleep(0.001)
            finished, _ = await asyncio.wait({closure}, timeout=0.5)
            go_on.set()
            assert (await new)["ok"] is True
            _ = await closure
            assert not finished, "the closure ended before a session it had admitted existed"
            assert service._sessions == {}

    run_scenario(scenario())


class _HeldTimers(ManualTimers):
    """The first wait lasts until the test ends it."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = threading.Event()
        self.go_on = threading.Event()

    def sleep(self, seconds: float) -> None:
        self.waiting.set()
        assert self.go_on.wait(10)
        super().sleep(seconds)


def test_a_closure_that_ends_does_not_reopen_the_service_under_another(
    unit_home: Path, hold_terminal: HoldTerminal
) -> None:
    session = hold_terminal("stubborn").session
    timers = _HeldTimers()
    control = FakeProcessControl(groups={session.pid: session.pid, os.getpid(): os.getpgrp()})
    service = make_service(unit_home, timers=timers, process_control=control)
    service._loop = asyncio.new_event_loop()  # never runs: nothing here ends the session
    service._sessions[session.name] = session
    slow = threading.Thread(
        target=lambda: service.close_everything(plan=replace(_AT_ONCE, grace_s=1.0))
    )
    slow.start()
    try:
        assert timers.waiting.wait(10)
        _ = service.close_everything(plan=_AT_ONCE)
        assert service._closing, "new sessions were let in while a closure was still running"
    finally:
        timers.go_on.set()
        slow.join(10)
        service._loop.close()
    assert not service._closing


def test_a_stopped_service_refuses_a_session_asked_for_on_an_open_connection(
    unit_home: Path,
) -> None:
    service = make_service(unit_home)

    async def scenario() -> dict[str, object]:
        async with serving(service, unit_home / "pty.sock"):
            pass
        return service.handle({"method": "new", "name": "too-late", "cwd": str(unit_home)})

    answer = run_scenario(scenario())

    assert answer["ok"] is False, "a session was started that nothing will ever close"
    assert "sessions are closing" in str(answer["error"])


def test_a_name_allocated_again_ends_the_session_it_replaces(
    unit_home: Path, hold_terminal: HoldTerminal
) -> None:
    held = hold_terminal("reborn")
    service = make_service(unit_home)

    async def scenario() -> None:
        async with serving(service, unit_home / "pty.sock"):
            held.shell.kill()
            _ = held.shell.wait(timeout=10)
            service._sessions["reborn"] = held.session
            request: dict[str, object] = {"method": "new", "name": "reborn", "cwd": str(unit_home)}
            assert (await asyncio.to_thread(service.handle, request))["ok"] is True
            assert await asyncio.to_thread(held.session.wait_dead, 5), (
                "nothing tears the replaced session down: its master stays open for good"
            )

    run_scenario(scenario())


def test_an_ended_session_is_never_read_again(unit_home: Path, hold_terminal: HoldTerminal) -> None:
    ended, successor = hold_terminal("ended").session, hold_terminal("successor")
    service = make_service(unit_home)

    async def scenario() -> None:
        async with serving(service, unit_home / "pty.sock"):
            number = ended.master_fd
            service._end(ended)
            assert await asyncio.to_thread(ended.wait_dead, 10)
            _ = os.dup2(successor.session.master_fd, number)  # the kernel reuses the number
            try:
                service._attach(ended, None)  # was on its way when the session ended
                _ = os.write(successor.slave, b"another session's output")
                await asyncio.sleep(0.05)
                assert bytes(ended._ring) == b"", "an ended session read another one's terminal"
            finally:
                _ = asyncio.get_running_loop().remove_reader(number)
                os.close(number)

    run_scenario(scenario())


# meiva:note
# A request whose session ends, and whose descriptor number is handed out again, after the handler
# has looked the session up and before it touches the terminal: `then` runs at the read of `key`.
class _RequestInterruptedAt(dict[str, object]):
    def __init__(self, key: str, then: Callable[[], None], **fields: object) -> None:
        super().__init__(fields)
        self._key, self._then = key, then

    def get(self, key: str, default: object = None, /) -> object:
        if key == self._key:
            self._then()
        return super().get(key, default)


@pytest.mark.parametrize(
    ("method", "last_field", "fields"),
    [("send", "data", {"data": "cm0gLXJmIC4N"}), ("resize", "rows", {"cols": 80, "rows": 24})],
)
def test_a_late_request_never_reaches_the_terminal_that_took_the_number(
    unit_home: Path,
    hold_terminal: HoldTerminal,
    method: str,
    last_field: str,
    fields: dict[str, object],
) -> None:
    ending, successor = hold_terminal("ending").session, hold_terminal("successor")
    service = make_service(unit_home)
    service._sessions["ending"] = ending
    before = os.get_terminal_size(successor.slave)

    def end_and_reuse_the_number() -> None:
        finish(ending, lambda _session: None, timers=SYSTEM_TIMERS)
        _ = os.dup2(successor.session.master_fd, ending.master_fd)

    answer = service.handle(
        _RequestInterruptedAt(
            last_field, end_and_reuse_the_number, method=method, name="ending", **fields
        )
    )

    os.close(ending.master_fd)
    os.set_blocking(successor.slave, False)
    with pytest.raises(BlockingIOError):
        _ = os.read(successor.slave, 64)
    assert os.get_terminal_size(successor.slave) == before
    assert answer["ok"] is False
    assert "session ending is gone" in str(answer["error"])


def test_two_large_sends_do_not_mix(unit_home: Path, hold_terminal: HoldTerminal) -> None:
    held = hold_terminal("shared")
    service = make_service(unit_home)
    service._sessions["shared"] = held.session
    texts = [b"a" * 30_000, b"b" * 30_000]

    def send(text: bytes) -> dict[str, object]:
        data = base64.b64encode(text).decode()
        return service.handle({"method": "send", "name": "shared", "data": data})

    with ThreadPoolExecutor(2) as clients:
        answers = [clients.submit(send, text) for text in texts]
        typed = b""
        while len(typed) < 60_000:
            typed += os.read(held.slave, 4096)

    assert [answer.result()["ok"] for answer in answers] == [True, True]
    assert typed in (texts[0] + texts[1], texts[1] + texts[0])


class _SlowProgram(ManualTimers):
    """Reads at most 4 KB of what is typed in each second the service waits for it."""

    def __init__(self, slave: int) -> None:
        super().__init__()
        self._slave = slave
        self.typed = b""

    def sleep(self, seconds: float) -> None:
        del seconds
        self.advance(1.0)
        self.typed += os.read(self._slave, 4096)


def test_a_send_to_a_slow_program_is_typed_to_the_end(
    unit_home: Path, hold_terminal: HoldTerminal
) -> None:
    held = hold_terminal("slow")
    program = _SlowProgram(held.slave)
    service = make_service(unit_home, timers=program)
    service._sessions["slow"] = held.session
    text = b"0123456789abcdef" * 20_000

    data = base64.b64encode(text).decode()
    answer = service.handle({"method": "send", "name": "slow", "data": data})

    assert answer["ok"] is True, answer
    assert program.monotonic() > 40, "the program was not slow"
    while len(program.typed) < len(text):
        program.sleep(0)
    assert program.typed == text


def test_a_send_to_a_program_that_reads_nothing_is_answered(
    unit_home: Path, hold_terminal: HoldTerminal
) -> None:
    held = hold_terminal("deaf")
    service = make_service(unit_home, timers=ManualTimers())
    service._sessions["deaf"] = held.session
    request: dict[str, object] = {"method": "send", "name": "deaf", "data": "eHh4" * 40_000}
    answers: list[dict[str, object]] = []
    sender = threading.Thread(target=lambda: answers.append(service.handle(request)), daemon=True)

    sender.start()
    sender.join(10)

    assert answers, "the request holds its thread for as long as the program does not read"
    assert answers[0]["ok"] is False
    assert "its program is not reading" in str(answers[0]["error"])
