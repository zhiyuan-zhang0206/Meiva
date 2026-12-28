from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import StreamEndReason
from base.lm.harness.session.acp.transport import AcpTransport, TransportClosedError


@asynccontextmanager
async def _peer(tmp_path: Path, how: str, *, seconds: float = 30) -> AsyncGenerator[AcpTransport]:
    marker = ("ACP_TEST_GENERATION", str(tmp_path))
    transport = AcpTransport(
        cwd=tmp_path,
        environ={**os.environ, marker[0]: marker[1]},
        owner_uid=os.getuid(),
        process_marker=marker,
        settle_seconds=5,
        request_seconds=seconds,
        executable_label="fixture",
    )
    await transport.start(
        (sys.executable, str(Path(__file__).with_name("failing_stdio.py")), how),
        secrets=(),
        on_stderr=lambda _line: None,
    )
    try:
        yield transport
    finally:
        await transport.close()


async def test_a_request_without_an_answer_says_which_one(tmp_path: Path) -> None:
    async with _peer(tmp_path, "silent", seconds=1) as transport:
        with pytest.raises(TimeoutError, match=r"fixture ACP initialize: no answer in 1 s"):
            _ = await transport.initialize()


async def test_a_frame_nested_too_deep_ends_the_stream_and_not_its_owner(tmp_path: Path) -> None:
    async with _peer(tmp_path, "too-deep") as transport:
        with pytest.raises(TransportClosedError, match="invalid ACP frame"):
            _ = await transport.initialize()


async def test_a_request_the_dead_peer_left_does_not_hide_its_other_frames(tmp_path: Path) -> None:
    async with _peer(tmp_path, "refused-request") as transport:
        initialize = asyncio.create_task(transport.initialize())
        await asyncio.sleep(0)
        # The host is busy until the peer is gone, so its frames are read after the exit.
        time.sleep(2)
        assert await initialize == {"protocolVersion": 1}
        await transport.wait_stdout_end()
        end = await transport.stream_end()
        assert end.stream_end.reason is StreamEndReason.PROCESS_ERROR
        assert "exit code: 7" in str(end)


async def test_a_frame_cut_off_by_the_exit_is_reported_as_the_exit(tmp_path: Path) -> None:
    async with _peer(tmp_path, "cut-off") as transport:
        _ = await transport.initialize()
        await transport.wait_stdout_end()
        end = await transport.stream_end()
        assert end.stream_end.reason is StreamEndReason.PROCESS_ERROR
        assert "exit code: 7" in str(end)
