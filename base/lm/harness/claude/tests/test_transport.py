from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import psutil
import pytest

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.process_lifecycle import WORKLOAD_NICE
from base.lm.harness.claude.frames import TransportClosedError
from base.lm.harness.claude.transport import ClaudeSubprocessTransport

FAKE_CLI = Path(__file__).with_name("fake_stdio_cli.py")


def _transport(
    tmp_path: Path,
    *,
    environ: dict[str, str] | None = None,
    max_buffer_size: int = 1024 * 1024,
) -> ClaudeSubprocessTransport:
    return ClaudeSubprocessTransport(
        (sys.executable, str(FAKE_CLI)),
        cwd=tmp_path,
        environ=environ or {},
        max_buffer_size=max_buffer_size,
    )


async def test_control_requests_and_large_frames_over_real_stdio(tmp_path: Path) -> None:
    transport = _transport(tmp_path)
    await transport.start()
    try:
        assert transport.pid is not None
        assert await transport.request("initialize", {"hooks": None}) == {
            "account": {"email": "dev@example.com"}
        }
        assert await transport.request("interrupt") == {"ok": True}
        assert await transport.request("stop_task", {"task_id": "t-1"}) == {"stopped": "t-1"}
        with pytest.raises(ValueError, match="unsupported Claude control request subtype"):
            _ = await transport.request("unknown_subtype")

        stream = transport.messages()
        init = await asyncio.wait_for(anext(stream), timeout=2)
        assert init["subtype"] == "init"

        await transport.write({"type": "user", "action": "trigger_inbound"})
        inbound = await asyncio.wait_for(anext(stream), timeout=2)
        assert inbound == {
            "type": "echo_reply",
            "reply": {
                "type": "control_response",
                "response": {
                    "subtype": "error",
                    "request_id": "cli-99",
                    "error": "unsupported control request: can_use_tool",
                },
            },
        }

        await transport.write({"type": "user", "action": "emit_large"})
        large = await asyncio.wait_for(anext(stream), timeout=2)
        message = large["message"]
        assert is_object_dict(message)
        content = message["content"]
        assert is_object_list(content)
        block = content[0]
        assert is_object_dict(block)
        text = block["text"]
        assert isinstance(text, str)
        assert len(text) == 200_000
    finally:
        await transport.close()
    assert transport.returncode is not None


async def test_startup_exit_redacts_stderr_and_fails_pending_request(tmp_path: Path) -> None:
    api_key_fixture = "sk-ant-test-value-redacted"
    transport = _transport(
        tmp_path,
        environ={"FAKE_MODE": "fail_fast", "ANTHROPIC_API_KEY": api_key_fixture},
    )
    await transport.start()
    try:
        with pytest.raises(TransportClosedError) as exc_info:
            _ = await transport.request("initialize", {"hooks": None}, timeout=5)
        message = str(exc_info.value)
        assert "exit code: 2" in message
        assert "startup failed" in message
        assert api_key_fixture not in message
        assert api_key_fixture not in transport.stderr_tail
        assert transport.returncode == 2
    finally:
        await transport.close()


async def test_malformed_stdout_frame_fails_closed(tmp_path: Path) -> None:
    transport = _transport(tmp_path)
    await transport.start()
    try:
        _ = await transport.request("initialize", {"hooks": None})
        await transport.write({"type": "user", "action": "emit_bad"})
        stream = transport.messages()
        _ = await asyncio.wait_for(anext(stream), timeout=2)
        with pytest.raises(RuntimeError, match="Claude stream failed"):
            async for _ in stream:
                pass
    finally:
        await transport.close()


async def test_oversized_frame_fails_closed(tmp_path: Path) -> None:
    transport = _transport(tmp_path, max_buffer_size=4096)
    await transport.start()
    try:
        _ = await transport.request("initialize", {"hooks": None})
        await transport.write({"type": "user", "action": "emit_large"})
        stream = transport.messages()
        _ = await asyncio.wait_for(anext(stream), timeout=2)
        with pytest.raises(RuntimeError, match="exceeded 4096 bytes"):
            async for _ in stream:
                pass
    finally:
        await transport.close()


async def test_close_stops_process_tree(tmp_path: Path) -> None:
    parent_before = os.getpriority(os.PRIO_PROCESS, 0)
    expected = max(parent_before, WORKLOAD_NICE)
    transport = _transport(tmp_path)
    await transport.start()
    child_pid: int | None = None
    try:
        assert transport.pid is not None
        assert os.getpriority(os.PRIO_PROCESS, transport.pid) == expected
        assert os.getpriority(os.PRIO_PROCESS, 0) == parent_before
        _ = await transport.request("initialize", {"hooks": None})
        stream = transport.messages()
        _ = await asyncio.wait_for(anext(stream), timeout=2)
        await transport.write({"type": "user", "action": "spawn_child"})
        spawned = await asyncio.wait_for(anext(stream), timeout=2)
        raw_pid = spawned["pid"]
        assert isinstance(raw_pid, int)
        child_pid = raw_pid
        assert psutil.pid_exists(child_pid)
        assert os.getpriority(os.PRIO_PROCESS, child_pid) == expected
    finally:
        await transport.close()
    assert transport.returncode is not None
    assert child_pid is not None
    assert not psutil.pid_exists(child_pid)


async def _with_a_full_stdin(
    tmp_path: Path,
) -> tuple[ClaudeSubprocessTransport, asyncio.Task[None]]:
    """A CLI that no longer reads its stdin, and an input that waits for it to."""
    transport = _transport(tmp_path)
    await transport.start()
    _ = await transport.request("initialize", {"hooks": None})
    await transport.write({"type": "user", "action": "stop_reading"})
    stuck = asyncio.create_task(transport.write({"type": "user", "text": "x" * 4_000_000}))
    await asyncio.sleep(0)
    return transport, stuck


async def test_output_is_read_while_the_cli_does_not_read_its_input(tmp_path: Path) -> None:
    transport, stuck = await _with_a_full_stdin(tmp_path)
    try:
        stream = transport.messages()
        assert (await asyncio.wait_for(anext(stream), timeout=5))["subtype"] == "init"
        assert await asyncio.wait_for(anext(stream), timeout=5) == {"type": "still_talking"}
        assert not stuck.done()
    finally:
        await transport.close()
        _ = await asyncio.gather(stuck, return_exceptions=True)


async def test_a_control_request_that_cannot_be_written_times_out(tmp_path: Path) -> None:
    transport, stuck = await _with_a_full_stdin(tmp_path)
    try:
        async with asyncio.timeout(5):
            with pytest.raises(TimeoutError, match="did not answer interrupt in time"):
                _ = await transport.request("interrupt", timeout=0.2)
        assert not stuck.done()
    finally:
        await transport.close()
        _ = await asyncio.gather(stuck, return_exceptions=True)


async def test_what_ended_the_cli_is_named_to_a_caller_that_comes_later(tmp_path: Path) -> None:
    transport = _transport(tmp_path, environ={"FAKE_MODE": "fail_fast"})
    await transport.start()
    try:
        assert [message async for message in transport.messages()] == []
        with pytest.raises(TransportClosedError, match=r"exit code: 2.*startup failed"):
            _ = await transport.request("initialize", {"hooks": None})
        with pytest.raises(TransportClosedError, match=r"exit code: 2.*startup failed"):
            await transport.write({"type": "user"})
    finally:
        await transport.close()
