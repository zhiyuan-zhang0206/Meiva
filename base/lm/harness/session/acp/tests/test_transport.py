from __future__ import annotations

import asyncio
import os
import stat
import sys
from pathlib import Path

from base.clock.tests.fakes import system_clock
from base.lm.harness.events import StreamEndReason
from base.lm.harness.session.acp.frames import session_update
from base.lm.harness.session.acp.transport import AcpTransport
from base.native_process.umask.tests.unit_umask import under_unit_umask

_CREATES_FILE = (
    Path(__file__).resolve().parents[5]
    / "native_process"
    / "umask"
    / "tests"
    / "child_creates_file.py"
)


async def test_load_response_separates_history_and_live_in_the_same_read(tmp_path: Path) -> None:
    marker = ("ACP_TEST_GENERATION", str(tmp_path))
    transport = AcpTransport(
        cwd=tmp_path,
        environ=dict([marker]),
        owner_uid=os.getuid(),
        process_marker=marker,
        clock=system_clock(),
        settle_seconds=1,
        request_seconds=5,
        harness="acp-test",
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


async def test_the_agent_process_creates_files_with_the_usual_modes_under_a_unit_umask(
    tmp_path: Path,
) -> None:
    made = tmp_path / "made"
    marker = ("ACP_TEST_GENERATION", str(tmp_path))
    transport = AcpTransport(
        cwd=tmp_path,
        environ=dict([marker]),
        owner_uid=os.getuid(),
        process_marker=marker,
        clock=system_clock(),
        settle_seconds=1,
        request_seconds=5,
        harness="acp-test",
        executable_label="fixture",
    )
    with under_unit_umask():
        await transport.start(
            (sys.executable, str(_CREATES_FILE), str(made), "--hold"), secrets=(), on_stderr=print
        )
    try:
        async with asyncio.timeout(10):
            while not made.exists():
                await asyncio.sleep(0.02)
    finally:
        await transport.close()
    assert stat.S_IMODE(made.stat().st_mode) == 0o644
