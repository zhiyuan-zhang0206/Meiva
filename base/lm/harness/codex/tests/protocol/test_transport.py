from __future__ import annotations

import asyncio
import os
import sys
from itertools import pairwise
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import (
    ArpEvent,
    AssistantText,
    SessionStarted,
    TurnCompleted,
    TurnStarted,
    Usage,
)
from base.clock.tests.fakes import system_clock
from base.host.env.process_lifecycle import WORKLOAD_NICE, ProcessKind, stop_plan
from base.host.env.processes import ProcessHomes, process_environment
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.codex import CodexConfig
from base.lm.harness.codex.app_server.transport import MAX_FRAME_BYTES, StdioAppServer
from base.lm.harness.codex.frames import (
    JsonObject,
    TransportClosedError,
    as_object,
)
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.codex.tests.support import ScriptedProbe
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records

SERVER = Path(__file__).resolve().parents[1] / "fake_stdio_server.py"


def transport(
    tmp_path: Path, *, timeout: float = 5.0, max_frame_bytes: int | None = None
) -> StdioAppServer:
    return StdioAppServer(
        [sys.executable, str(SERVER)],
        cwd=tmp_path,
        environ={},
        request_timeout=timeout,
        stderr=asyncio.subprocess.DEVNULL,
        max_frame_bytes=max_frame_bytes if max_frame_bytes is not None else MAX_FRAME_BYTES,
    )


async def test_request_reply_is_correlated_by_id(tmp_path: Path) -> None:
    server = transport(tmp_path)
    await server.start()
    try:
        assert await server.request("initialize", {}) == {"userAgent": "fake-stdio"}
        assert await server.request("echo", {"x": 1}) == {"echo": "echo"}
    finally:
        await server.close()


@pytest.mark.requires_host("linux")
async def test_codex_stdio_app_server_raises_real_oom_score_adj(tmp_path: Path) -> None:
    parent_before = Path("/proc/self/oom_score_adj").read_text(encoding="utf-8").strip()
    server = StdioAppServer(
        [sys.executable, str(SERVER)],
        cwd=tmp_path,
        environ={},
        request_timeout=5.0,
        stderr=asyncio.subprocess.DEVNULL,
        oom_score_adj=800,
    )
    await server.start()
    try:
        assert server.pid is not None
        assert (
            Path(f"/proc/{server.pid}/oom_score_adj").read_text(encoding="utf-8").strip() == "800"
        )
        assert await server.request("initialize", {}) == {"userAgent": "fake-stdio"}
        held = await server.request("hold_stderr", {})
        grand_pid = held["pid"]
        assert isinstance(grand_pid, int)
        assert Path(f"/proc/{grand_pid}/oom_score_adj").read_text(encoding="utf-8").strip() == "800"
        assert Path("/proc/self/oom_score_adj").read_text(encoding="utf-8").strip() == parent_before
    finally:
        (tmp_path / "release-stderr").touch()
        await server.close()
    assert server.returncode is not None


async def test_stderr_drains_oversized_lines_and_logs_following_diagnostics(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    server = StdioAppServer(
        [sys.executable, str(SERVER)], cwd=tmp_path, environ={}, agent_id=123, request_timeout=5.0
    )
    await server.start()
    try:
        assert await server.request("stderr_flood", {"bytes": 256 * 1024}) == {}
        assert await server.request("stderr_flood", {"bytes": 32 * 1024}) == {}
    finally:
        await server.close()
    all_stderr = [msg for msg in loguru_records.messages() if msg.startswith("codex stderr: ")]
    info_stderr = [
        msg for msg in loguru_records.messages("INFO") if msg.startswith("codex stderr: ")
    ]
    assert all_stderr == [
        "codex stderr: [stderr line exceeded the pipe reader limit]",
        "codex stderr: startup diagnostic",
        "codex stderr: " + "x" * 4096 + " [stderr line truncated]",
        "codex stderr: startup diagnostic",
    ]
    assert info_stderr == all_stderr
    extras = loguru_records.extras(level="INFO", message="codex stderr: ")
    assert len(extras) == 4
    assert all(extra.get("agent_id") == 123 for extra in extras)


async def test_close_reaps_app_server_while_descendant_keeps_stderr_open(tmp_path: Path) -> None:
    parent_before = os.getpriority(os.PRIO_PROCESS, 0)
    expected = max(parent_before, WORKLOAD_NICE)
    server = StdioAppServer([sys.executable, str(SERVER)], cwd=tmp_path, environ={}, agent_id=123)
    await server.start()
    try:
        assert server.pid is not None
        assert os.getpriority(os.PRIO_PROCESS, server.pid) == expected
        assert os.getpriority(os.PRIO_PROCESS, 0) == parent_before
        grand_pid = (await server.request("hold_stderr", {}))["pid"]
        assert isinstance(grand_pid, int)
        assert os.getpriority(os.PRIO_PROCESS, grand_pid) == expected
        await asyncio.wait_for(server.close(), timeout=2)
        assert server.returncode is not None
    finally:
        (tmp_path / "release-stderr").touch()
        await server.close()


async def test_probe_stops_the_group_after_app_server_exits(tmp_path: Path) -> None:
    parent_before = os.getpriority(os.PRIO_PROCESS, 0)
    plan = stop_plan(ProcessKind.EXTERNAL_PROBE, harness="codex")
    server = StdioAppServer(
        [sys.executable, str(SERVER)],
        cwd=tmp_path,
        environ={},
        probe_stop=plan,
        stderr=asyncio.subprocess.PIPE,
    )
    await server.start()
    try:
        assert server.pid is not None
        assert os.getpgid(server.pid) == server.pid
        assert os.getpriority(os.PRIO_PROCESS, server.pid) == parent_before
        assert isinstance((await server.request("hold_stderr", {}))["pid"], int)
        await server.close()
        assert server.stderr is not None
        # The descendant holds stderr open until the marker is written or its group stops.
        async with asyncio.timeout(5):
            assert await server.stderr.read() == b""
    finally:
        (tmp_path / "release-stderr").touch()
        await server.close()


async def test_codex_stderr_credentials_are_removed_from_the_log(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    canary = "synthetic-stderr-fixture"
    server = StdioAppServer(
        [sys.executable, str(SERVER)],
        cwd=tmp_path,
        environ={"OPENAI_API_KEY": canary},
        agent_id=123,
    )
    try:
        await server.start()
        assert await server.request("stderr_secret", {}) == {}
        for _ in range(100):
            if any("codex stderr:" in line for line in loguru_records.messages()):
                break
            await asyncio.sleep(0.05)
    finally:
        await server.close()
    lines = [line for line in loguru_records.messages() if "codex stderr:" in line]
    assert len(lines) == 1
    assert canary not in lines[0]
    assert "OPENAI_API_KEY=*** diagnostic_value=***" in lines[0]
    assert loguru_records.extras(message=lines[0])[0]["agent_id"] == 123


async def test_server_request_is_answered_on_the_same_pipe(tmp_path: Path) -> None:
    async def handler(method: str, params: JsonObject) -> JsonObject:
        assert method == "item/commandExecution/requestApproval"
        assert params == {"command": "echo hi"}
        return {"decision": "decline"}

    server = transport(tmp_path)
    server.on_request(handler)
    await server.start()
    try:
        result = await server.request("ask", {})
        assert result == {"answer": {"decision": "decline"}}
    finally:
        await server.close()


async def test_request_times_out_and_fails_fast_after_the_peer_exits(tmp_path: Path) -> None:
    server = transport(tmp_path, timeout=0.2)
    await server.start()
    try:
        with pytest.raises(TimeoutError):
            await server.request("hang", {})
        await server.request("quit", {})
        for _ in range(100):
            if server.closed:
                break
            await asyncio.sleep(0.01)
        assert server.closed is True
        with pytest.raises(TransportClosedError):
            await server.request("echo", {})
    finally:
        await server.close()


async def test_a_request_the_peer_does_not_read_times_out_and_leaves_the_stream_usable(
    tmp_path: Path,
) -> None:
    server = transport(tmp_path)
    await server.start()
    try:
        assert await server.request("hold_stdin", {}) == {}
        async with asyncio.timeout(5):
            with pytest.raises(TimeoutError, match="did not answer unread in time"):
                _ = await server.request("unread", {"blob": "x" * 2**20}, timeout=0.2)
            with pytest.raises(TimeoutError, match="did not answer queued in time"):
                _ = await server.request("queued", {}, timeout=0.2)
        (tmp_path / "release-stdin").touch()
        assert await server.request("echo", {}) == {"echo": "echo"}
    finally:
        (tmp_path / "release-stdin").touch()
        await server.close()


async def test_a_line_that_is_not_text_does_not_end_the_stream(tmp_path: Path) -> None:
    server = transport(tmp_path)
    await server.start()
    try:
        assert await server.request("noise", {}) == {}
        assert await server.request("echo", {}) == {"echo": "echo"}
    finally:
        await server.close()


async def test_transport_copies_only_its_explicit_environment_before_start(tmp_path: Path) -> None:
    supplied = {"SESSION_VALUE": "captured"}
    server = StdioAppServer(
        [sys.executable, str(SERVER)], cwd=tmp_path, environ=supplied, request_timeout=5
    )
    supplied["SESSION_VALUE"] = "changed-after-construction"
    try:
        await server.start()
        observed = await server.request("environment", {})
        assert observed.get("SESSION_VALUE") == "captured"
        assert "PYTEST_CURRENT_TEST" not in observed
        assert "MEIVA_HOME" not in observed
    finally:
        await server.close()


async def test_app_server_receives_the_closed_cli_recipe(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    proxy = "http://fixture.invalid:8443"
    environment = process_environment(
        ProcessKind.EXTERNAL_CLI,
        environ={
            "HOME": "/ambient-home",
            "OPENAI_API_KEY": "ambient",
            "CODEX_HOME": "/ambient",
            "HTTPS_PROXY": proxy,
        },
        homes=ProcessHomes(home, home / "host", home / "meiva"),
        harness="codex",
    )
    server = StdioAppServer(
        [sys.executable, str(SERVER)], cwd=home, environ=environment, request_timeout=5
    )
    try:
        await server.start()
        observed = await server.request("environment", {})
        assert observed["HOME"] == str(home)
        assert observed["HTTPS_PROXY"] == proxy
        assert "OPENAI_API_KEY" not in observed
        assert "CODEX_HOME" not in observed
    finally:
        await server.close()


async def test_reply_above_eight_mib_is_received_whole(tmp_path: Path) -> None:
    payload_bytes = 10 * 1024 * 1024
    server = transport(tmp_path, timeout=15.0)
    await server.start()
    try:
        result = await server.request("large_reply", {"bytes": payload_bytes})
        thread = as_object(result.get("thread"))
        assert thread["id"] == "thread-big"
        blob = thread["blob"]
        assert isinstance(blob, str) and len(blob) == payload_bytes
        assert await server.request("echo", {}) == {"echo": "echo"}
    finally:
        await server.close()


async def test_trailing_frame_without_newline_at_eof_settles_request(tmp_path: Path) -> None:
    payload_bytes = 128 * 1024
    server = transport(tmp_path)
    await server.start()
    try:
        result = await server.request("eof_reply", {"bytes": payload_bytes})
        assert result["eof"] is True
        blob = result["blob"]
        assert isinstance(blob, str) and len(blob) == payload_bytes
    finally:
        await server.close()


@pytest.mark.parametrize("method", ["large_reply", "unterminated_flood"])
async def test_frame_exceeding_max_frame_bytes_closes_the_transport(
    tmp_path: Path, method: str
) -> None:
    server = transport(tmp_path, timeout=5.0, max_frame_bytes=4096)
    await server.start()
    try:
        with pytest.raises(TransportClosedError, match="stdout frame exceeded 4096 bytes"):
            _ = await server.request(method, {"bytes": 16384})
        assert server.closed is True
    finally:
        await server.close()


async def test_thread_handshake_keeps_parent_frames_from_one_stdio_write(
    tmp_path: Path,
) -> None:
    server = transport(tmp_path)
    session = CodexSession(
        CodexConfig(cwd=tmp_path),
        transport=server,
        probe=ScriptedProbe(),
        environ={},
        binding=SessionBinding(),
        clock=system_clock(),
    )
    try:
        await session.start(resume="requested-parent")
        assert await server.request("echo", {}) == {"echo": "echo"}
        assert not session.background_work()
    finally:
        await session.close()
    events = [event async for event in session.events()]
    assert "private child" not in repr(events)
    _assert_parent_turn(events)


def _assert_parent_turn(events: list[ArpEvent]) -> None:
    assert isinstance(events[0], SessionStarted) and events[0].session_id == "parent"
    (started,) = [event for event in events if isinstance(event, TurnStarted)]
    (reply,) = [event for event in events if isinstance(event, AssistantText)]
    (completed,) = [event for event in events if isinstance(event, TurnCompleted)]
    assert started.turn_id == reply.turn_id == completed.turn_id
    assert reply.text == completed.text == "native reply"
    assert completed.usage == Usage(12, 4, cache_read_input_tokens=2)


async def test_thread_handshake_reports_buffer_overflow_before_dispatch(tmp_path: Path) -> None:
    server = transport(tmp_path)
    session = CodexSession(
        CodexConfig(cwd=tmp_path, max_buffered_events=1),
        transport=server,
        probe=ScriptedProbe(),
        environ={},
        binding=SessionBinding(),
        clock=system_clock(),
    )
    try:
        with pytest.raises(RuntimeError, match="too many notifications before the Codex thread"):
            await session.start(resume="parent")
    finally:
        await session.close()
    events = [event async for event in session.events()]
    assert not any(isinstance(event, SessionStarted | TurnStarted) for event in events)


def test_session_command_disables_native_memory(tmp_path: Path) -> None:
    config = CodexConfig(cwd=tmp_path, extra_args=("-c", "features.memories=true"))
    command = config.session_command()
    enable = command.index("features.memories=true")
    disable = command.index("features.memories=false")
    assert command[enable - 1] == command[disable - 1] == "-c"
    assert enable < disable
    assert ("-c", "memories.generate_memories=false") in pairwise(command)
    assert ("-c", "memories.use_memories=false") in pairwise(command)
