import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import IO
from uuid import UUID

import pytest

from meiva_harness.agent.execution.protocol import (
    describe_context,
    make_request_path,
    make_result_path,
    read_result,
    write_request,
)
from meiva_harness.agent.execution.tests.launch import exec_launch
from meiva_harness.agent.tests.execution.test_exec_child import (
    AGENT_ID,
    child_env,
    spawn_real_child,
)
from meiva_harness.context.turn.tests.fixtures import exec_context


def _text_stream(stream: IO[str]) -> IO[str]:
    return stream


@pytest.mark.requires_host("linux")
def test_child_helpers_block_interrupt_and_timeout_signals(tmp_path: Path) -> None:
    # meiva:note
    # Read each live thread's kernel mask. Sending a process signal alone can pass
    # by chance when several threads are eligible to receive it.
    code = """
import signal
import threading
from pathlib import Path

signals = {signal.SIGINT, signal.SIGTERM}
assert signals.isdisjoint(signal.pthread_sigmask(signal.SIG_BLOCK, []))
threads = threading.enumerate()
watch = next(t for t in threads if t.name == "parent-stdin-death-watch")
watchdog = next(t for t in threads if isinstance(t, threading.Timer))
for thread in (watch, watchdog):
    status = Path(f"/proc/self/task/{thread.native_id}/status").read_text()
    mask = int(status.split("SigBlk:")[1].split()[0], 16)
    for sig in signals:
        assert mask & (1 << (sig - 1)), (thread.name, sig)
"""
    proc, _, result = spawn_real_child(tmp_path, code)
    assert proc.returncode == 0, proc.stderr
    assert read_result(result).kind == "done", proc.stdout


def test_child_sigterm_writes_timed_out_envelope(tmp_path: Path) -> None:
    exec_dir = tmp_path / "exec"
    request_path = make_request_path(exec_dir, agent_id=AGENT_ID, request_id=UUID(int=1))
    result_path = make_result_path(exec_dir, agent_id=AGENT_ID, result_id=UUID(int=2))
    write_request(
        request_path,
        code="import time\nprint('before sleep', flush=True)\ntime.sleep(60)",
        context=describe_context(exec_context(424242).require_identity()),
        timeout_s=60.0,
        state=None,
        launch=exec_launch(),
    )
    env = child_env(tmp_path, request_path, result_path)
    # meiva:note
    # The host's end of stdin stays open until the child exits: end-of-file tells it to kill its group.
    proc = subprocess.Popen(
        [sys.executable, "-I", "-X", "utf8", "-m", "meiva_harness.agent.execution.child"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    assert proc.stdout is not None
    stdout = _text_stream(proc.stdout)
    deadline = time.monotonic() + 30
    out = ""
    while "before sleep" not in out:
        if time.monotonic() > deadline:
            proc.kill()
            pytest.fail(f"child never reached the sleep; output so far: {out!r}")
        out += stdout.readline()
    os.kill(proc.pid, signal.SIGTERM)
    out += stdout.read()
    assert proc.wait(timeout=60) == 0
    assert "before sleep" in out
    payload = read_result(result_path)
    assert payload.kind == "timed_out"


def test_child_turns_a_sigterm_during_boot_into_a_crash_envelope(tmp_path: Path) -> None:
    exec_dir = tmp_path / "exec"
    request_path = make_request_path(exec_dir, agent_id=AGENT_ID, request_id=UUID(int=1))
    result_path = make_result_path(exec_dir, agent_id=AGENT_ID, result_id=UUID(int=2))
    os.mkfifo(request_path)
    # meiva:note
    # The request file is a pipe nobody writes to, so the child blocks reading its request.
    # Opening the write end without blocking succeeds only once the child holds the read end,
    # which proves it is past boot and waiting there.
    proc = subprocess.Popen(
        [sys.executable, "-I", "-X", "utf8", "-m", "meiva_harness.agent.execution.child"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=child_env(tmp_path, request_path, result_path),
    )
    writer = -1
    deadline = time.monotonic() + 60
    try:
        while writer < 0:
            try:
                writer = os.open(request_path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                assert proc.poll() is None, "the child exited before reading its request"
                assert time.monotonic() < deadline, "the child never reached its request"
                time.sleep(0.05)
        os.kill(proc.pid, signal.SIGTERM)
        assert proc.wait(timeout=60) == 0
    finally:
        if writer >= 0:
            os.close(writer)
        if proc.poll() is None:
            proc.kill()
        if proc.stdin is not None:
            proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.close()

    payload = read_result(result_path)
    assert payload.kind == "crashed"
    assert payload.exc_type == "TimeoutError"
    assert payload.code_reached is False
