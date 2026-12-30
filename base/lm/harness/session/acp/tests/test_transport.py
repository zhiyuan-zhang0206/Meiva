from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from pathlib import Path

import psutil
import pytest

from base.api_contracts.harness.arp.events import StreamEndReason
from base.host.env.process_lifecycle import WORKLOAD_NICE
from base.lm.harness.process import READ_CHUNK_BYTES, PsutilChildProbe
from base.lm.harness.session.acp.frames import session_update
from base.lm.harness.session.acp.transport import AcpTransport, close_after_exit
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL, ProcessControl
from base.native_process.tests.fake_process_control import FakeProcessControl


async def test_load_response_separates_history_and_live_in_the_same_read(tmp_path: Path) -> None:
    marker = ("ACP_TEST_GENERATION", str(tmp_path))
    transport = AcpTransport(
        cwd=tmp_path,
        environ=dict([marker]),
        owner_uid=os.getuid(),
        process_marker=marker,
        settle_seconds=1,
        request_seconds=5,
        executable_label="fixture",
    )
    stderr: list[str] = []
    await transport.start(
        (sys.executable, str(Path(__file__).with_name("load_stdio.py"))),
        secrets=(),
        on_stderr=stderr.append,
    )
    try:
        _ = await transport.initialize()
        session_id = await transport.open_session(resume="one")
        assert session_id == "one"
        async with asyncio.timeout(5):
            updates = [session_update(frame, session_id) async for frame in transport.events()]
        assert updates == [{"text": "live"}]
        end = await transport.stream_end()
        assert end.stream_end.reason is StreamEndReason.PROTOCOL_ERROR
        assert "exactly one of result or error" in str(end)
        await transport.wait_for_exit()
        assert stderr == ["final stderr without a newline"]
    finally:
        await transport.close()


async def test_closing_keeps_the_exit_code_when_the_loop_has_not_seen_the_exit(
    tmp_path: Path,
) -> None:
    loop = asyncio.get_running_loop()
    protocol = asyncio.subprocess.SubprocessStreamProtocol(limit=READ_CHUNK_BYTES, loop=loop)
    fifo = tmp_path / "go"
    os.mkfifo(fifo)
    io, _ = await loop.subprocess_exec(
        lambda: protocol, "/bin/sh", "-c", 'read _ < "$1"; exit 3', "sh", str(fifo)
    )
    process = asyncio.subprocess.Process(io, protocol, loop)
    # Everything up to the call runs without giving the loop a turn. On Linux the child is then
    # dead and uncollected. On macOS asyncio's own thread may have collected it already.
    _ = fifo.write_text("go\n")
    with contextlib.suppress(psutil.NoSuchProcess):
        child = psutil.Process(process.pid)
        while child.status() != psutil.STATUS_ZOMBIE:
            pass
    await close_after_exit(process, io, timeout_s=5)
    assert await process.wait() == 3


async def _with_a_child(
    tmp_path: Path, control: ProcessControl
) -> tuple[AcpTransport, psutil.Process, list[psutil.Process]]:
    marker = ("ACP_TEST_GENERATION", str(tmp_path))
    fork = tmp_path / "fork"
    os.mkfifo(fork)
    transport = AcpTransport(
        cwd=tmp_path,
        environ={**os.environ, marker[0]: marker[1]},
        owner_uid=os.getuid(),
        process_marker=marker,
        settle_seconds=0.1,
        request_seconds=5,
        executable_label="fixture",
        process_control=control,
    )
    # `start` lowers the priority of the new session's group after the spawn. A child the kernel
    # is still copying at that moment joins the group too late and keeps the old priority (seen on
    # Linux CI), so the shell forks only once `start` has returned and the FIFO lets it go.
    await transport.start(
        ("/bin/sh", "-c", 'read _ < "$1"; sleep 60 & wait', "sh", str(fork)),
        secrets=(),
        on_stderr=lambda _line: None,
    )
    _ = fork.write_text("go\n")
    assert transport.pid is not None
    root = psutil.Process(transport.pid)
    async with asyncio.timeout(5):
        while not (children := root.children()):
            await asyncio.sleep(0.01)
    return transport, root, children


def _executing(child: psutil.Process) -> bool:
    # A stopped orphan stays a zombie until init collects it, and `is_running()` counts a zombie.
    return PsutilChildProbe().is_alive(child.pid)


async def test_the_first_close_stops_what_a_crashed_process_left(tmp_path: Path) -> None:
    parent_before = os.getpriority(os.PRIO_PROCESS, 0)
    expected = max(parent_before, WORKLOAD_NICE)
    transport, root, children = await _with_a_child(tmp_path, SYSTEM_PROCESS_CONTROL)
    assert os.getpriority(os.PRIO_PROCESS, root.pid) == expected
    assert all(os.getpriority(os.PRIO_PROCESS, child.pid) == expected for child in children)
    assert os.getpriority(os.PRIO_PROCESS, 0) == parent_before
    root.kill()
    _ = await asyncio.to_thread(psutil.wait_procs, [root], timeout=5)
    assert all(child.is_running() for child in children)
    await transport.close()
    assert not any(map(_executing, children))


async def test_the_next_close_stops_the_processes_that_the_last_one_left(tmp_path: Path) -> None:
    control = FakeProcessControl(forward_to=SYSTEM_PROCESS_CONTROL)
    transport, _, children = await _with_a_child(tmp_path, control)
    control.session_error = RuntimeError("the process table could not be read")
    with pytest.raises(RuntimeError, match="could not be read"):
        await transport.close(broken=True)
    assert all(child.is_running() for child in children)
    control.session_error = None
    await transport.close(broken=True)
    assert not any(map(_executing, children))
    assert transport.close_isolated
