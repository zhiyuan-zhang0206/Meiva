from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

from base.api_contracts.harness.arp.events import SessionFailed, StreamEndReason, TurnFaulted
from base.clock.tests.fakes import system_clock
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.session import AgySession
from base.lm.harness.antigravity.tests.fake_failing import PANIC
from base.lm.harness.antigravity.tests.support import Harness
from base.lm.harness.antigravity.transport import AgyTransport
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session.mcp_server import StdioMcpServer
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records

PEER = Path(__file__).parent.with_name("fake_failing.py")


def _config(cwd: Path, *flags: str, request_seconds: float = 30.0) -> AntigravityConfig:
    return AntigravityConfig(
        cwd=cwd,
        executable=(sys.executable, str(PEER)),
        extra_args=flags,
        startup_request_seconds=request_seconds,
    )


def _transport(config: AntigravityConfig) -> AgyTransport:
    return AgyTransport(
        config,
        environ={"HOME": str(config.cwd)},
        owner_uid=os.getuid(),
        generation_id=uuid4().hex,
        clock=system_clock(),
    )


async def _open(transport: AgyTransport, method: str) -> str:
    if method == "session/fork":
        return await transport.fork_session(source="conv-source")
    return await transport.open_session(resume="conv-acp" if method == "session/load" else None)


@pytest.mark.parametrize(
    "method", ["initialize", "session/new", "session/load", "session/fork", "session/set_model"]
)
async def test_an_exit_during_setup_reports_its_code_and_stderr(
    tmp_path: Path, method: str
) -> None:
    transport = _transport(_config(tmp_path, "--at", method, "--then", "exit"))
    await transport.start()
    try:
        with pytest.raises(RuntimeError, match=rf"(?s){method}.*exit=7.*{PANIC}"):
            _ = await _open(transport, method)
    finally:
        await transport.close()


@pytest.mark.parametrize("method", ["initialize", "session/new", "session/set_model"])
async def test_a_setup_request_that_is_never_answered_is_named(tmp_path: Path, method: str) -> None:
    config = _config(tmp_path, "--at", method, "--then", "stall", request_seconds=2.0)
    transport = _transport(config)
    await transport.start()
    try:
        async with asyncio.timeout(60):
            while not transport.acp.stderr_tail:
                await asyncio.sleep(0.01)
        with pytest.raises(RuntimeError, match=rf"(?s){method}.*no answer.*{PANIC}"):
            _ = await _open(transport, method)
    finally:
        await transport.close()


async def _session(config: AntigravityConfig) -> Harness:
    home = config.cwd / "home"
    session = AgySession(
        config,
        environ={"HOME": str(home)},
        transport_factory=lambda: _transport(config),
        binding=SessionBinding(),
        clock=system_clock(),
        home=home,
    )
    await session.start()
    return Harness(session, config.cwd)


async def test_an_exit_during_a_turn_reports_its_code_and_stderr(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    harness = await _session(_config(tmp_path, "--at", "session/prompt", "--then", "exit"))
    try:
        await harness.session.deliver([HarnessInput.of("first", "go")])
        fault = await harness.wait_for_type(TurnFaulted)
        failed = await harness.wait_for_type(SessionFailed)
        for error in (fault.error, failed.error):
            assert "exit code: 7" in error and PANIC in error
        assert failed.stream_end is not None and failed.stream_end.exit_code == 7
        # The host opens its sessions without an agent id; their stderr is logged as well.
        assert any(PANIC in record["message"] for record in loguru_records)
    finally:
        await harness.stop()


async def test_a_request_the_dead_cli_left_does_not_hide_why_it_exited(tmp_path: Path) -> None:
    flags = ("--before-prompt-end", "session/prompt", "--at", "session/prompt", "--then", "exit")
    harness = await _session(_config(tmp_path, *flags))
    session = harness.session
    try:
        await session.deliver([HarnessInput.of("first", "go")])
        # The host is busy until the CLI is gone, so the request is read after the exit.
        time.sleep(1)
        failed = await harness.wait_for_type(SessionFailed)
        assert "exit code: 7" in failed.error
        assert failed.stream_end is not None
        assert failed.stream_end.reason is StreamEndReason.PROCESS_ERROR
    finally:
        await harness.stop()


def _server(name: str, code: str) -> StdioMcpServer:
    return StdioMcpServer(name, Path(sys.executable), ("-c", code, name))


async def test_mcp_servers_that_are_not_running_are_reported(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    servers = (
        _server("up", "import sys; print('up', flush=True); sys.stdin.read()"),
        _server("exits", "raise SystemExit(1)"),
        StdioMcpServer("absent", tmp_path / "absent"),
    )
    transport = _transport(_config(tmp_path))
    await transport.start(agent_id=7)
    try:
        _ = await transport.open_session(resume=None, mcp_servers=servers)
    finally:
        await transport.close()
    records = loguru_records.extras(event="agy_mcp_server_unmounted")
    assert [(r["server"], r["agent_id"]) for r in records] == [("exits", 7), ("absent", 7)]


async def test_no_warning_when_every_mcp_server_runs(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    servers = (_server("up", "import sys; print('up', flush=True); sys.stdin.read()"),)
    transport = _transport(_config(tmp_path))
    await transport.start()
    try:
        _ = await transport.open_session(resume="conv-acp", mcp_servers=servers)
    finally:
        await transport.close()
    assert not loguru_records.extras(event="agy_mcp_server_unmounted")


async def test_an_error_in_the_transcript_watch_faults_the_turn_and_keeps_the_peer(
    tmp_path: Path,
) -> None:
    harness = await _session(_config(tmp_path, "--at", "session/prompt", "--then", "stall"))
    session = harness.session
    try:
        await session.deliver([HarnessInput.of("first", "go")])
        pid = session.cli_pid
        [ledger] = (tmp_path / "home").rglob("meiva-inputs.jsonl")
        _ = ledger.with_name("transcript_full.jsonl").write_text('{"type": "SYSTEM_MESSAGE"}\n')
        _ = ledger.write_text("not a ledger line\n")
        async with asyncio.timeout(10):
            _ = await harness.wait_for_type(TurnFaulted)
        _ = ledger.write_text("")
        assert session.active_turn_id is None and pid is not None and session.cli_pid == pid
    finally:
        await harness.stop()
