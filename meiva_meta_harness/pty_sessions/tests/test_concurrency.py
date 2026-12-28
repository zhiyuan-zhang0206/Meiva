"""Many sessions streaming output while new ones are forked, all in one process.

The service forks every shell from a request thread of a multi-threaded process.
The child does only what cannot wait on a lock another thread held at the fork
(`session.fork_shell`), and the proof is this load: twenty sessions printing
continuously, a few of them with a live screen model, while threads allocate more.
A fork child that deadlocks shows as a shell that never answers.
Every new shell must produce its own output under that same load; independent
checks use a bounded pool so socket round trips do not serialize forty checks.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import pytest

from meiva.support.sessions.pty import client
from meiva_meta_harness.pty_sessions.tests.client import pty_shells as support
from meiva_meta_harness.pty_sessions.tests.client.pty_shells import new, type_line, wait_for
from meiva_meta_harness.pty_sessions.tests.pty_service import pty_service as pty_service
from meiva_meta_harness.pty_sessions.tests.pty_service import service_socket

pytestmark = [
    pytest.mark.usefixtures("pty_service"),
]

_STREAMING = 20
_WITH_SCREEN = 5
_THREADS = 8
_PER_THREAD = 5


def _start_streaming(home: Path) -> list[str]:
    streaming = [f"meiva-stress-stream-{i}" for i in range(_STREAMING)]
    for name in streaming:
        new(home, name, home)
    for name in streaming[:_WITH_SCREEN]:
        # Builds the live pyte model while the shell is quiet: every byte printed from now on
        # feeds it. Built after the flood starts, the first capture would replay a full 2 MiB
        # ring through pure-Python pyte (seconds of CPU) against twenty spinning `yes` processes.
        client.capture(name, 20, scrollback=True, socket_path=service_socket(home))
    for name in streaming:
        type_line(home, name, "yes streaming-output")
    return streaming


def _allocate_concurrently(home: Path) -> tuple[dict[str, bool], list[BaseException]]:
    created: dict[str, bool] = {}
    errors: list[BaseException] = []
    lock = threading.Lock()

    def allocate(worker: int) -> None:
        for index in range(_PER_THREAD):
            name = f"meiva-stress-new-{worker}-{index}"
            try:
                result = new(home, name, home)
            except BaseException as exc:  # reported by the caller's assertion
                with lock:
                    errors.append(exc)
                return
            with lock:
                created[name] = result

    workers = [threading.Thread(target=allocate, args=(w,)) for w in range(_THREADS)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=120)
    assert not any(worker.is_alive() for worker in workers), "an allocation never returned"
    return created, errors


def _assert_shell_responds(home: Path, name: str) -> None:
    type_line(home, name, f"echo alive-{name}")
    support.output_until(home, name, f"alive-{name}")


def test_new_sessions_fork_cleanly_while_other_sessions_stream_output(unit_home: Path) -> None:
    streaming = _start_streaming(unit_home)

    created, errors = _allocate_concurrently(unit_home)

    assert not errors, errors
    assert len(created) == _THREADS * _PER_THREAD and all(created.values())

    # Every freshly forked shell is a working shell, not a child stuck between fork and exec.
    with ThreadPoolExecutor(max_workers=_THREADS) as checks:
        # Consume every result: a failed shell check must fail the test in the caller.
        list(checks.map(partial(_assert_shell_responds, unit_home), created))
    # The streaming sessions kept streaming through all of it.
    assert wait_for(
        lambda: (
            "streaming-output"
            in client.capture(
                streaming[0], 5, scrollback=False, socket_path=service_socket(unit_home)
            )
        )
    )
    assert {s.name for s in client.list_sessions(socket_path=service_socket(unit_home))} == set(
        streaming
    ) | set(created)
