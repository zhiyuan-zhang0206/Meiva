from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import (
    AssistantText,
    ContextCompacted,
    ContextUsage,
    RateLimitObserved,
    ReasoningDelta,
    SessionStarted,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnStarted,
)
from base.clock.tests.fakes import system_clock
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.codex import CodexConfig
from base.lm.harness.codex.app_server.requests import open_thread_request
from base.lm.harness.codex.frames import JsonObject, JsonRpcError, RequestParams
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.codex.tests.fake_app_server import FakeAppServer
from base.lm.harness.codex.tests.support import start
from base.lm.harness.delivery.tests.sent import send, send_nowait
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.failure import (
    CompactWhileRunningError,
    HarnessCompactError,
    HarnessConfigurationError,
)
from base.lm.harness.session.mcp_server import StdioMcpServer
from base.log import logger


async def test_selected_model_and_effort_reach_every_codex_turn(tmp_path: Path) -> None:
    harness = await start(
        tmp_path,
        model="gpt-6-astra",
        reasoning_effort="ultra",
    )
    try:
        for index in range(2):
            ticket = await send(harness, f"turn {index}")
            await harness.turn_started(index + 1)
            params = [
                params for method, params in harness.server.requests if method == "turn/start"
            ][-1]
            assert params["model"] == "gpt-6-astra"
            assert params["effort"] == "ultra"
            harness.server.message("done")
            harness.server.complete()
            await asyncio.wait_for(ticket.outcome(), 2)
    finally:
        await harness.stop()


async def test_start_binds_the_thread_and_handshakes(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    harness = await start(tmp_path, registry=registry, agent_id=3)
    try:
        started = await harness.wait_for_event(SessionStarted)
        assert started.session_id == "thread-1"
        record = registry.load(3, harness="codex")
        assert record is not None and record.session_id == started.session_id
        assert record.resumes == 0
        assert harness.server.started is True
        assert harness.server.methods()[:2] == ["initialize", "thread/start"]
        assert ("initialized", None) in harness.server.notifications
    finally:
        await harness.stop()


@pytest.mark.parametrize("resume", [None, "thread-1"])
async def test_thread_disables_only_inherited_servers_at_denied_endpoints(
    tmp_path: Path,
    resume: str | None,
) -> None:
    bridge = "http://127.0.0.1:8280/mcp/local"
    server = FakeAppServer(
        config={
            "mcp_servers": {
                "meiva_local": {"url": bridge},
                "project-bridge": {"url": bridge + "/"},
                "other-port": {"url": "http://127.0.0.1:8800/mcp/local"},
                "other-path": {"url": bridge + "-notes"},
                "stdio": {"command": "/bin/tool"},
            }
        }
    )
    config = CodexConfig(
        cwd=tmp_path,
        denied_mcp_urls=(bridge,),
        mcp_servers=(StdioMcpServer("meiva_chrome", Path("/bin/bridge")),),
    )
    session = CodexSession(
        config,
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        transport=server,
        clock=system_clock(),
    )
    await session.start(resume=resume)
    try:
        read, opened = server.requests[-2:]
        assert read == ("config/read", {"cwd": str(tmp_path)})
        assert opened[0] == ("thread/resume" if resume else "thread/start")
        assert opened[1]["config"] == {
            "shell_environment_policy": {"inherit": "all"},
            "mcp_servers.meiva_local.enabled": False,
            "mcp_servers.project-bridge.enabled": False,
            "mcp_servers.meiva_chrome": {"command": "/bin/bridge", "args": [], "env": {}},
        }
    finally:
        await session.close()


async def test_turn_streams_text_and_reports_usage(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        ticket = await send(harness, "do the thing")
        await harness.turn_started()
        harness.server.delta("PO")
        harness.server.delta("NG")
        harness.server.message("PONG")
        harness.server.usage(input_tokens=100, output_tokens=7, cached_input_tokens=40)
        harness.server.complete()
        outcome = await asyncio.wait_for(ticket.outcome(), 2)
        assert outcome.text == "PONG"
        assert outcome.subtype == "completed"
        assert outcome.is_error is False
        assert outcome.usage.input_tokens == 100
        assert outcome.usage.output_tokens == 7
        assert outcome.usage.cache_read_input_tokens == 40
        assert outcome.cost_usd is None
        assert harness.session.totals.turns == 1
        assert harness.session.totals.input_tokens == 100
        completed = await harness.wait_for_event(TurnCompleted)
        assert completed.duration_ms == 12
        assert completed.cumulative_cost_usd is None
    finally:
        await harness.stop()


async def test_each_message_item_streams_as_its_own_block(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        ticket = await send(harness, "explain")
        await harness.turn_started()
        harness.server.delta("I will ", item_id="msg-a")
        harness.server.reasoning_delta("Weighing the options")
        harness.server.delta("look.", item_id="msg-a")
        harness.server.message("I will look.", item_id="msg-a", phase="commentary")
        harness.server.delta("Done.", item_id="msg-b")
        harness.server.message("Done.", item_id="msg-b")
        harness.server.complete()
        await asyncio.wait_for(ticket.outcome(), 2)
        (started,) = harness.of(TurnStarted)
        assert started.provider_turn_id == harness.server.current_turn
        deltas = harness.of(TextDelta)
        assert {delta.turn_id for delta in deltas} == {started.turn_id}
        assert [(event.block, event.text) for event in deltas] == [
            ("msg-a", "I will "),
            ("msg-a", "look."),
            ("msg-b", "Done."),
        ]
        assert [event.text for event in harness.of(AssistantText)] == ["I will look.", "Done."]
        assert not harness.of(ReasoningDelta)
    finally:
        await harness.stop()


async def test_only_an_explicit_direct_message_item_marks_bound_drafts(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        ticket = await send(harness, "explain")
        await harness.turn_started()
        scope = {"threadId": harness.server.thread_id, "turnId": harness.server.current_turn}
        for block, config in (
            ("commentary", {"phase": "commentary", "delivery": None}),
            ("async", {"phase": "final_answer", "delivery": "async"}),
            ("legacy", {"phase": "final_answer"}),
            ("null-phase", {"phase": None, "delivery": None}),
            ("bound", {"phase": "final_answer", "delivery": None}),
        ):
            harness.server.emit(
                "item/started",
                {**scope, "item": {"type": "agentMessage", "id": block, "text": "", **config}},
            )
            harness.server.delta(block, item_id=block)
        harness.server.emit(
            "item/agentMessage/delta",
            {"turnId": harness.server.current_turn, "itemId": "bound", "delta": "no thread"},
        )
        harness.server.delta("missing origin", item_id="unknown")
        harness.server.message("public reply", item_id="bound", phase="final_answer")
        harness.server.delta("late", item_id="bound")
        harness.server.complete()
        _ = await asyncio.wait_for(ticket.outcome(), 2)
        deltas = [event for event in harness.events if isinstance(event, TextDelta)]
        assert [(event.text, event.reply_evidence) for event in deltas if event.reply_evidence] == [
            (block, "codex_reply") for block in ("commentary", "null-phase", "bound")
        ]
    finally:
        await harness.stop()


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_collaboration_tool_reports_both_items_during_the_turn(
    tmp_path: Path, status: str
) -> None:
    harness = await start(tmp_path)
    try:
        ticket = await send(harness, "Delegate the work")
        await harness.turn_started()
        item: dict[str, object] = {
            "type": "collabAgentToolCall",
            "id": "collab-1",
            "tool": "spawnAgent",
            "senderThreadId": "thread-1",
            "receiverThreadIds": [],
            "prompt": "Read the tests",
            "agentsStates": {},
            "status": "inProgress",
        }
        scope = {"threadId": "thread-1", "turnId": harness.server.current_turn}
        harness.server.emit("item/started", {**scope, "item": item})
        started = await harness.wait_for_event(ToolUse)
        assert started == ToolUse(
            turn_id=ticket.turn_id,
            tool_use_id="collab-1",
            name="spawnAgent",
            tool_input={"receiverThreadIds": [], "prompt": "Read the tests"},
        )

        completed_item = {
            **item,
            "status": status,
            "receiverThreadIds": ["child-thread"],
            "agentsStates": {"child-thread": {"status": "running"}},
        }
        harness.server.emit("item/completed", {**scope, "item": completed_item})
        result = await harness.wait_for_event(ToolResult)
        assert result.turn_id == ticket.turn_id
        assert result.tool_use_id == "collab-1"
        assert result.is_error == (status != "completed")
        assert json.loads(result.content) == {
            "status": status,
            "receiverThreadIds": ["child-thread"],
            "agentsStates": {"child-thread": {"status": "running"}},
        }
        assert harness.of(TurnCompleted) == []

        harness.server.complete()
        await asyncio.wait_for(ticket.outcome(), 2)
        _ = await harness.wait_for_event(TurnCompleted)
        assert len(harness.of(TurnCompleted)) == 1
    finally:
        await harness.stop()


async def test_failed_turn_reports_the_server_error(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        ticket = await send(harness, "do the thing")
        await harness.turn_started()
        harness.server.complete(status="failed", error="usage limit reached")
        outcome = await asyncio.wait_for(ticket.outcome(), 2)
        assert outcome.is_error is True
        assert outcome.subtype == "failed"
        assert outcome.stop_reason == "usage limit reached"
    finally:
        await harness.stop()


async def test_resume_uses_the_registry(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    registry.save(
        SessionRecord(
            agent_id=7,
            session_id="thread-old",
            cwd=str(tmp_path),
            model="",
            created_at=now,
            updated_at=now,
            harness="codex",
        )
    )
    harness = await start(tmp_path, registry=registry, agent_id=7)
    try:
        assert harness.session.resumed is True
        resume_params = harness.server.params_for("thread/resume")[0]
        assert resume_params["threadId"] == "thread-old"
        assert resume_params["cwd"] == str(tmp_path)
        assert resume_params["approvalPolicy"] == "never"
        assert resume_params["sandbox"] == "danger-full-access"
        assert resume_params["config"] == {"shell_environment_policy": {"inherit": "all"}}
        assert "thread/start" not in harness.server.methods()
        record = registry.load(7, harness="codex")
        assert record is not None
        assert record.session_id == "thread-old"
        assert record.resumes == 1
    finally:
        await harness.stop()


async def test_a_resume_failure_is_raised_and_the_record_kept(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    registry.save(
        SessionRecord(
            agent_id=7,
            session_id="thread-gone",
            cwd=str(tmp_path),
            model="",
            created_at=now,
            updated_at=now,
            harness="codex",
        )
    )
    server = FakeAppServer(resume_fails=True)
    with pytest.raises(JsonRpcError, match="thread not found"):
        await start(tmp_path, server=server, registry=registry, agent_id=7)
    assert "thread/resume" in server.methods()
    assert "thread/start" not in server.methods()
    record = registry.load(7, harness="codex")
    assert record is not None
    assert record.session_id == "thread-gone"
    assert record.resumes == 0


async def test_resuming_a_thread_codex_does_not_hold_is_a_refused_open(tmp_path: Path) -> None:
    class NoRollout(FakeAppServer):
        def _resume_thread(self, params: RequestParams) -> JsonObject:
            raise JsonRpcError(-32600, f"no rollout found for thread id {params['threadId']}")

    registry = FileSessionRegistry(tmp_path / "registry")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    registry.save(
        SessionRecord(
            agent_id=7,
            session_id="thread-gone",
            cwd=str(tmp_path),
            model="",
            created_at=now,
            updated_at=now,
            harness="codex",
        )
    )
    with pytest.raises(HarnessConfigurationError, match="no rollout found"):
        await start(tmp_path, server=NoRollout(), registry=registry, agent_id=7)


async def test_stale_resumed_turn_notification_is_replaced_by_authoritative_turn_id(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, resume="thread-1")
    try:
        ticket = await send(harness, "heartbeat check-in")
        harness.server.usage(
            input_tokens=999,
            output_tokens=99,
            cached_input_tokens=500,
            turn_id="stale-resumed-turn",
        )
        await harness.turn_started()
        harness.server.delta("All ", turn_id="codex-turn-1")
        harness.server.delta("clear.", turn_id="codex-turn-1")
        harness.server.message("All clear.", turn_id="codex-turn-1")
        harness.server.usage(
            input_tokens=120,
            output_tokens=15,
            cached_input_tokens=80,
            turn_id="codex-turn-1",
        )
        harness.server.complete(turn_id="codex-turn-1")
        outcome = await asyncio.wait_for(ticket.outcome(), 2)
        assert outcome.text == "All clear."
        assert outcome.usage.input_tokens == 120
        assert outcome.usage.output_tokens == 15
        assert outcome.usage.cache_read_input_tokens == 80
    finally:
        await harness.stop()


async def test_usage_accumulates_across_turns(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        first = await send(harness, "one")
        await harness.turn_started(1)
        harness.server.usage(input_tokens=10, output_tokens=2, cached_input_tokens=4)
        harness.server.message("a")
        harness.server.complete()
        await first.outcome()
        second = await send(harness, "two")
        await harness.turn_started(2)
        harness.server.usage(input_tokens=20, output_tokens=3, cached_input_tokens=6)
        harness.server.message("b")
        harness.server.complete()
        await second.outcome()
        totals = harness.session.totals
        assert totals.turns == 2
        assert totals.input_tokens == 30
        assert totals.output_tokens == 5
        assert totals.cache_read_input_tokens == 10
    finally:
        await harness.stop()


async def test_local_and_provider_turn_ids_stay_distinct_across_restart(tmp_path: Path) -> None:
    starts: list[TurnStarted] = []
    for provider_id in ("provider-before-restart", "provider-after-restart"):
        server = FakeAppServer()
        server.turn_start_id = provider_id
        harness = await start(tmp_path, server=server)
        try:
            ticket = await send(harness, "continue")
            await harness.turn_started()
            server.delta("reply", item_id="msg-block")
            server.complete()
            _ = await asyncio.wait_for(ticket.outcome(), 2)
            (started,) = harness.of(TurnStarted)
            (delta,) = harness.of(TextDelta)
            assert delta.turn_id == started.turn_id
            assert started.provider_turn_id == provider_id
            starts.append(started)
        finally:
            await harness.stop()
    assert starts[0].turn_id != starts[1].turn_id
    assert starts[0].provider_turn_id != starts[1].provider_turn_id


async def test_context_usage_follows_the_token_usage_notification(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        ticket = await send(harness, "measure")
        await harness.turn_started()
        harness.server.usage(input_tokens=80, output_tokens=20, cached_input_tokens=40)
        harness.server.complete()
        _ = await asyncio.wait_for(ticket.outcome(), 2)
        (usage,) = harness.of(ContextUsage)
        started = harness.of(TurnStarted)[0]
        assert usage == ContextUsage(
            used_tokens=100,
            window_tokens=200000,
            turn_id=started.turn_id,
            generation=harness.session.generation,
        )
        assert harness.session.context_usage() == usage
    finally:
        await harness.stop()


async def test_compact_sends_thread_compact_start(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.compact()
        assert harness.server.methods()[-1] == "thread/compact/start"
        assert harness.server.params_for("thread/compact/start") == [{"threadId": "thread-1"}]
        _ = await harness.wait_for_event(ContextCompacted)
        (compacted,) = harness.of(ContextCompacted)
        assert compacted.turn_id is None
        assert not harness.of(TurnStarted)
        assert not harness.of(TurnCompleted)
        assert harness.session.totals.turns == 0
    finally:
        await harness.stop()


async def test_compact_cli_error_raises_harness_compact_error(tmp_path: Path) -> None:
    server = FakeAppServer()
    server.compact_error = JsonRpcError(-32603, "compaction refused")
    harness = await start(tmp_path, server=server)
    try:
        with pytest.raises(HarnessCompactError, match="compaction refused"):
            await harness.session.compact()
        assert not harness.of(ContextCompacted)
        assert harness.session.totals.turns == 0
    finally:
        await harness.stop()


async def test_compact_without_context_compaction_item_raises(tmp_path: Path) -> None:
    server = FakeAppServer()
    server.compact_no_item = True
    harness = await start(tmp_path, server=server)
    try:
        with pytest.raises(HarnessCompactError, match="contextCompaction"):
            await harness.session.compact()
        assert not harness.of(ContextCompacted)
        assert not harness.of(TurnStarted)
        assert harness.session.totals.turns == 0
    finally:
        await harness.stop()


async def test_compact_error_notification_raises_harness_compact_error(tmp_path: Path) -> None:
    server = FakeAppServer()
    server.compact_turn_error_notification = "provider compact failure"
    harness = await start(tmp_path, server=server)
    try:
        with pytest.raises(HarnessCompactError, match="provider compact failure"):
            await harness.session.compact()
        assert not harness.of(ContextCompacted)
        assert harness.session.totals.turns == 0
    finally:
        await harness.stop()


async def test_compact_refuses_while_a_turn_is_running(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        ticket = await send(harness, "turn")
        await harness.turn_started()
        with pytest.raises(CompactWhileRunningError):
            await harness.session.compact()
        assert "thread/compact/start" not in harness.server.methods()
        harness.server.complete()
        _ = await asyncio.wait_for(ticket.outcome(), 2)
    finally:
        await harness.stop()


async def test_compact_transport_close_during_request_raises(tmp_path: Path) -> None:
    server = FakeAppServer()
    server.compact_gate = asyncio.get_running_loop().create_future()
    harness = await start(tmp_path, server=server)
    try:
        task = asyncio.create_task(harness.session.compact())
        await harness.wait_until(lambda: "thread/compact/start" in server.methods())
        server.disconnect("app-server closed its stdout")
        with pytest.raises(HarnessCompactError, match="closed during compaction"):
            await task
    finally:
        await harness.stop()


async def test_rate_limits_emit_even_while_turn_start_is_in_flight(tmp_path: Path) -> None:
    server = FakeAppServer()
    server.turn_start_gate = asyncio.get_running_loop().create_future()
    harness = await start(tmp_path, server=server)
    try:
        ticket = send_nowait(harness, "hello")
        await harness.wait_until(lambda: bool(server.params_for("turn/start")))
        server.emit(
            "account/rateLimits/updated",
            {
                "rateLimits": {
                    "limitId": "codex",
                    "primary": {"usedPercent": 55, "resetsAt": 1797613200},
                }
            },
        )
        observed = await harness.wait_for_event(RateLimitObserved)
        assert observed == RateLimitObserved(
            status="allowed",
            utilization=0.55,
            resets_at=1797613200,
            rate_limit_type="primary",
            session_id="thread-1",
        )
        server.turn_start_gate.set_result(None)
        await harness.turn_started()
        server.complete()
        _ = await asyncio.wait_for(ticket.outcome(), 2)
    finally:
        await harness.stop()


async def test_0180_notifications_and_elicitation_and_service_tier(tmp_path: Path) -> None:
    messages: list[tuple[str, str]] = []
    handler_id = logger.add(
        lambda msg: messages.append((msg.record["level"].name, msg.record["message"]))
    )
    harness = await start(tmp_path, service_tier="fast")
    try:
        assert harness.server.params_for("thread/start")[0]["serviceTier"] == "fast"
        ticket = await send(harness, "run mcp tool")
        await harness.turn_started()
        assert harness.server.params_for("turn/start")[0]["serviceTier"] == "fast"
        turn_id = harness.server.current_turn

        harness.server.emit(
            "model/rerouted",
            {
                "threadId": "thread-1",
                "turnId": turn_id,
                "fromModel": "gpt-fake",
                "toModel": "gpt-safe",
                "reason": "highRiskCyberActivity",
            },
        )
        harness.server.emit(
            "model/safetyBuffering/updated",
            {
                "threadId": "thread-1",
                "turnId": turn_id,
                "model": "gpt-safe",
                "showBufferingUi": True,
                "fasterModel": "gpt-fast",
                "reasons": ["policy"],
                "useCases": ["security"],
            },
        )
        harness.server.emit(
            "modelProvider/authRecoveryStarted",
            {
                "threadId": "thread-1",
                "turnId": turn_id,
                "provider": "openai",
                "message": "Refreshing session",
            },
        )
        harness.server.emit(
            "modelProvider/authRecoveryCompleted",
            {
                "threadId": "thread-1",
                "turnId": turn_id,
                "provider": "openai",
                "message": "Session refreshed",
            },
        )

        reply = await harness.server.ask(
            "mcpServer/elicitation/request",
            {"serverName": "docs", "mode": "form", "message": "Provide token"},
        )
        assert reply == {"action": "decline"}

        harness.server.message("done")
        harness.server.complete()
        outcome = await asyncio.wait_for(ticket.outcome(), 2)
        assert outcome.permission_denials == ("mcp elicitation: docs",)
        assert harness.session.model == "gpt-safe"

        assert any(level == "WARNING" and "rerouted" in text for level, text in messages)
        assert any(level == "WARNING" and "safety buffering" in text for level, text in messages)
        assert any(
            level == "WARNING" and "auth recovery started" in text for level, text in messages
        )
        assert any(
            level == "INFO" and "auth recovery completed" in text for level, text in messages
        )
        assert any(level == "WARNING" and "MCP elicitation" in text for level, text in messages)
    finally:
        logger.remove(handler_id)
        await harness.stop()


class _ForkClock:
    def now(self) -> datetime:
        return datetime(2026, 12, 25, tzinfo=UTC)

    def monotonic(self) -> float:
        return 1.0

    async def asleep(self, seconds: float) -> None:
        _ = seconds
        await asyncio.sleep(0)


def test_open_thread_request_builds_thread_fork_payload(tmp_path: Path) -> None:
    config = CodexConfig(cwd=tmp_path, model="gpt-6.2-sol")
    method, params = open_thread_request(None, config, fork_from="thread-source")
    assert method == "thread/fork"
    assert params["threadId"] == "thread-source"
    assert params["cwd"] == str(tmp_path)
    assert params["model"] == "gpt-6.2-sol"
    with pytest.raises(ValueError, match="cannot set both resume and fork_from"):
        _ = open_thread_request("thread-a", config, fork_from="thread-b")


def test_codex_session_forks_into_distinct_thread(tmp_path: Path) -> None:
    async def run() -> None:
        transport = FakeAppServer(fork_thread_id="thread-child")
        session = CodexSession(
            CodexConfig(cwd=tmp_path, model="gpt-6.2-sol"),
            environ={},
            binding=SessionBinding(),
            transport=transport,
            clock=_ForkClock(),
        )
        await session.start(fork_from="thread-source")
        try:
            assert session.session_id == "thread-child"
            fork_calls = transport.params_for("thread/fork")
            assert len(fork_calls) == 1
            assert fork_calls[0]["threadId"] == "thread-source"
            assert not transport.params_for("thread/resume")
            assert not transport.params_for("thread/start")
        finally:
            await session.close()

    asyncio.run(run())


def test_codex_session_fork_rejects_same_id_and_missing_rollout(tmp_path: Path) -> None:
    async def run_same() -> None:
        transport = FakeAppServer(fork_thread_id="thread-source")
        session = CodexSession(
            CodexConfig(cwd=tmp_path),
            environ={},
            binding=SessionBinding(),
            transport=transport,
            clock=_ForkClock(),
        )
        with pytest.raises(RuntimeError, match="distinct child thread id"):
            await session.start(fork_from="thread-source")
        await session.close()

    async def run_missing() -> None:
        transport = FakeAppServer(
            fork_error=JsonRpcError(-32600, "no rollout found for thread id thread-source")
        )
        session = CodexSession(
            CodexConfig(cwd=tmp_path),
            environ={},
            binding=SessionBinding(),
            transport=transport,
            clock=_ForkClock(),
        )
        with pytest.raises(HarnessConfigurationError, match="cannot fork the thread"):
            await session.start(fork_from="thread-source")
        await session.close()

    asyncio.run(run_same())
    asyncio.run(run_missing())
