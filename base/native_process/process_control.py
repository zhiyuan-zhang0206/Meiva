# meiva:note
# `ProcessControl`: the port for signalling processes and reading their groups and sessions.
#
# Signalling a process or a process group, and asking which group or session a pid belongs to,
# are the calls whose failure a test has to cause: a denied signal, a group that stays live after
# SIGKILL, a process that vanished between two reads. A component that does any of these takes
# `process_control: ProcessControl` as a required argument (no default) and calls it instead of
# `os.kill`, `os.killpg`, `os.getpgid` and `os.getsid`. The composition root passes
# `SYSTEM_PROCESS_CONTROL`; a test passes `FakeProcessControl` from
# `base/native_process/tests/fake_process_control.py`, or the system one when it signals a real
# child it started itself. A test never patches `os.kill` and its siblings.
#
# Observing who is in a group (psutil, `/proc`, libproc) is not signalling and stays in
# `ownership`; the port holds only the four calls above.

from __future__ import annotations

import asyncio
import os
import select
from contextlib import closing
from typing import Protocol

from base.native_process.os_platform import is_linux, is_macos
from base.native_process.pidfd import open_process


class ProcessControl(Protocol):
    """The four process calls a component makes through the operating system.

    Every parameter is positional so that a fake may name them freely. Each method raises what
    the matching `os` function raises (`ProcessLookupError`, `PermissionError`).
    """

    def kill(self, pid: int, signum: int, /) -> None:
        """Send `signum` to one process; signal 0 only probes that it exists."""
        ...

    def killpg(self, pgid: int, signum: int, /) -> None:
        """Send `signum` to every member of a process group; signal 0 only probes the group."""
        ...

    def getpgid(self, pid: int, /) -> int:
        """The process group id of `pid`."""
        ...

    def getsid(self, pid: int, /) -> int:
        """The session id of `pid`."""
        ...


class _SystemProcessControl:
    """The real calls."""

    def kill(self, pid: int, signum: int, /) -> None:
        os.kill(pid, signum)

    def killpg(self, pgid: int, signum: int, /) -> None:
        os.killpg(pgid, signum)

    def getpgid(self, pid: int, /) -> int:
        return os.getpgid(pid)

    def getsid(self, pid: int, /) -> int:
        return os.getsid(pid)


SYSTEM_PROCESS_CONTROL: ProcessControl = _SystemProcessControl()


async def wait_for_exit_notification(pid: int) -> None:
    # meiva:link services/supervision/meiva_root/docs/closure.md
    try:
        if is_linux():
            await _wait_with_pidfd(pid)
        elif is_macos():
            with closing(select.kqueue()) as queue:
                event = select.kevent(
                    pid,
                    filter=select.KQ_FILTER_PROC,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                    fflags=select.KQ_NOTE_EXIT,
                )
                _ = queue.control([event], 0)
                await _wait_until_readable(queue.fileno())
    except OSError:
        return


async def _wait_with_pidfd(pid: int) -> None:
    try:
        descriptor = open_process(pid)
    except RuntimeError:
        return
    try:
        await _wait_until_readable(descriptor)
    finally:
        os.close(descriptor)


async def _wait_until_readable(descriptor: int) -> None:
    loop = asyncio.get_running_loop()
    readable = asyncio.Event()
    loop.add_reader(descriptor, readable.set)
    try:
        await readable.wait()
    finally:
        _ = loop.remove_reader(descriptor)
