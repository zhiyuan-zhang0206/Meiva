import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.graph.claim._dispatch import fork_marker_text
from agent.graph.claim.harness_read_sink import recorded_output_keys_in_file
from agent.graph.claim.harness_turn import harness_turn_node
from agent.graph.claim.tests.claim_support import make_runtime, snapshot_items, thread_config
from agent.graph.claim.tests.cursor_fixture import fresh_snapshot_cursor as fresh_snapshot_cursor
from agent.graph.claim.tests.harness_support import (
    FakeEngine,
    ProbeTimers,
    RuntimeFixture,
    config,
    insert_row,
    row_status,
    turn_events,
    wait_until,
    with_virtual_clock,
)
from agent.graph.claim.tests.harness_support import harness_runtime as harness_runtime
from agent.graph.claim.tests.harness_support import hosted_resources as hosted_resources
from agent.graph.llm_errors import HarnessTurnHaltedError
from agent.ownership.tests.ownership_support import agent_row
from agent.state import AgentState
from base.agents.messages.harness_input_key import HANDBACK_COUNT_FIELD, INPUT_KEY_FIELD
from base.agents.recovery.breaker import HALT_REASON_TURN_STALLED
from base.agents.tests.units import spawn_agent
from base.api_contracts.agent_contract import Harness
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db.code_version_gate import ProcessDbGate
from base.events.live.tests.live_capture import LiveEvents
from base.lm.catalog import ModelCatalog
from base.lm.harness import BridgeEvent, HarnessInput, InputInContext
from base.lm.harness.antigravity.tests.support import sent_request
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.session.transcript.record_file import RecordFile
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


def test_by_who_self_returns_yourself():
    from agent.graph.claim.node import by_who

    assert by_who("self") == "yourself"


def test_by_who_uppercase_self_passthrough():
    from agent.graph.claim.node import by_who

    assert by_who("SELF") == "SELF"
    assert by_who("Self") == "Self"
    assert by_who("SELF:UPDATE") == "SELF:UPDATE"


def test_by_who_external_source_passthrough():
    from agent.graph.claim.node import by_who

    assert by_who("user") == "user"
    assert by_who("user") == "user"
    assert by_who("agent:42") == "agent:42"
    assert by_who("system") == "system"


def test_by_who_self_prefix_does_not_match_self():
    from agent.graph.claim.node import by_who

    assert by_who("selfish") == "selfish"
    assert by_who("self_other") == "self_other"
    assert by_who("self:other") == "self:other"


async def test_claim_node_idle_enter_publishes_full_window_snapshot(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    live_events: LiveEvents,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    from langchain_core.messages import SystemMessage

    from agent.graph.claim.node import claim_node

    tid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )

    state = AgentState()
    state.messages = [SystemMessage(content="prompt")]
    await claim_node(
        state,
        make_runtime(
            ops_pool=aops_pool, event_publisher=live_events.publisher, database_gate=database_gate
        ),
        thread_config(
            tid,
        ),
    )
    snaps = [
        event for event in await live_events.object_events() if event["role"] == "timeline_snapshot"
    ]
    assert len(snaps) == 1
    assert snaps[0]["msg_count"] == 1
    items = snapshot_items(snaps)
    assert [it["item_id"] for it in items] == ["0.0"]
    assert items[0]["kind"] == "system_prompt"


def test_claim_will_idle_shares_the_impl_and_wrapper_contract() -> None:

    from langchain_core.messages import HumanMessage, SystemMessage

    from agent.graph.claim.node import claim_will_idle
    from agent.state_channels import CIRCUIT_REASON_BILLING, CircuitState

    fresh = AgentState()
    fresh.messages = [SystemMessage(content="prompt")]
    assert claim_will_idle(fresh)

    parked = AgentState()
    parked.messages = [HumanMessage(content="hello")]
    parked.circuit = CircuitState(open=True, reason=CIRCUIT_REASON_BILLING)
    assert claim_will_idle(parked)


def test_a_native_fork_marker_names_no_directory() -> None:
    text = fork_marker_text("[t] ", "agent:7", 9, None)
    assert text.startswith("[t] You have been forked from agent:7. ")
    assert text.endswith("Continue as agent 9.")
    assert "working directory" not in text


def test_an_external_fork_marker_names_the_childs_workspace() -> None:
    text = fork_marker_text("", "agent:7", 9, Path("/home/meiva/workspaces/9"))
    assert text.endswith(
        "Continue as agent 9. Your working directory is now /home/meiva/workspaces/9."
    )


def _row_meta(db: psycopg.Connection, inbound_id: int) -> tuple[dict[str, object] | None, object]:
    db.commit()
    row = db.execute(
        "SELECT payload, claimed_at FROM inbound_messages WHERE id = %s",
        (inbound_id,),
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def _halt_state(db: psycopg.Connection, agent_id: int) -> tuple[object, object, object]:
    db.commit()
    row = db.execute(
        "SELECT permanent_reject_streak, last_permanent_reject_reason, wake_suppress_reason "
        "FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone()
    assert row is not None
    return row[0], row[1], row[2]


async def _start_virtual_turn(
    db: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    engine: FakeEngine,
    *,
    prompt: str = "start job",
) -> tuple[int, int, ProbeTimers, asyncio.Task[object]]:
    aid = agent_row(db)
    chat_id = insert_row(db, aid, "chat", "user", prompt)
    timers = ProbeTimers(start=100.0)
    rt = with_virtual_clock(harness_runtime(engine, agent_id=aid), timers)
    task: asyncio.Task[object] = asyncio.create_task(
        harness_turn_node(AgentState(), rt, config(aid))
    )
    await engine.wait_deliveries(1)
    await wait_until(lambda: row_status(db, chat_id) == "done", "initial input committed")
    return aid, chat_id, timers, task


@pytest.mark.parametrize("recorded_kind", ["reply", "tool_call"])
async def test_stall_refuses_to_requeue_when_persisted_transcript_has_reply_or_tool(
    recorded_kind: str,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    engine = FakeEngine(script=turn_events)
    async with asyncio.timeout(10):
        agent_id, chat_id, timers, task = await _start_virtual_turn(
            db_conn, harness_runtime, engine
        )
        assert engine.record is not None
        if recorded_kind == "reply":
            engine.record.write(
                "PLANNER_RESPONSE", content="MEIVA_DISPLAY_TO_USER\nAlready answered"
            )
        else:
            engine.record.write(
                "PLANNER_RESPONSE",
                tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo ran"}}],
            )
        await timers.advance_and_probe(engine, 899.0)
        assert not task.done()
        timers.advance(1.0)
        engine.notify_inbound()
        with pytest.raises(HarnessTurnHaltedError) as halted:
            await task

    assert halted.value.reason == HALT_REASON_TURN_STALLED
    assert halted.value.requeued_inbound_ids == ()
    assert row_status(db_conn, chat_id) == "done"
    payload, _claimed_at = _row_meta(db_conn, chat_id)
    assert payload is None or HANDBACK_COUNT_FIELD not in payload
    assert _halt_state(db_conn, agent_id) == (1, HALT_REASON_TURN_STALLED, None)
    (warning,) = loguru_records.extras(event="harness_turn_stalled", level="WARNING")
    assert warning["requeued_count"] == 0


async def test_steered_stall_requeues_only_unanswered_input_when_earlier_input_has_recorded_output(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    def script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        if len(engine.delivered) == 1:
            return turn_events(inputs)
        return [InputInContext(item.key, "t1", 1) for item in inputs]

    engine = FakeEngine(script=script)
    async with asyncio.timeout(10):
        agent_id, chat1, timers, task = await _start_virtual_turn(
            db_conn, harness_runtime, engine, prompt="first question"
        )
        assert engine.record is not None
        engine.record.write("PLANNER_RESPONSE", content="MEIVA_DISPLAY_TO_USER\nReply to chat1")
        chat2 = insert_row(db_conn, agent_id, "chat", "user", "steered question")
        engine.notify_inbound()
        await engine.wait_deliveries(2)
        await wait_until(lambda: row_status(db_conn, chat2) == "done", "steered chat in context")
        await timers.advance_and_probe(engine, 899.0)
        assert not task.done()
        timers.advance(1.0)
        engine.notify_inbound()
        with pytest.raises(HarnessTurnHaltedError) as halted:
            await task

    assert halted.value.reason == HALT_REASON_TURN_STALLED
    assert halted.value.requeued_inbound_ids == (chat2,)
    assert row_status(db_conn, chat1) == "done"
    assert row_status(db_conn, chat2) == "pending"
    payload, claimed_at = _row_meta(db_conn, chat2)
    assert claimed_at is None and payload is not None
    assert INPUT_KEY_FIELD not in payload and payload[HANDBACK_COUNT_FIELD] == 1
    (warning,) = loguru_records.extras(event="harness_turn_stalled", level="WARNING")
    assert warning["requeued_count"] == 1


@pytest.mark.parametrize("noise", ["reasoning", "error"])
async def test_stall_still_requeues_when_persisted_transcript_has_only_reasoning_or_error(
    noise: str,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    engine = FakeEngine(script=turn_events)
    async with asyncio.timeout(10):
        agent_id, chat_id, timers, task = await _start_virtual_turn(
            db_conn, harness_runtime, engine
        )
        assert engine.record is not None
        if noise == "reasoning":
            engine.record.write("PLANNER_RESPONSE", thinking="still thinking, no answer yet")
        else:
            engine.record.write("ERROR_MESSAGE", error="Individual quota reached.")
        timers.advance(900.0)
        engine.notify_inbound()
        with pytest.raises(HarnessTurnHaltedError) as halted:
            await task

    assert halted.value.reason == HALT_REASON_TURN_STALLED
    assert halted.value.requeued_inbound_ids == (chat_id,)
    assert row_status(db_conn, chat_id) == "pending"
    assert _halt_state(db_conn, agent_id) == (1, HALT_REASON_TURN_STALLED, None)


def test_recorded_output_keys_in_file_across_harnesses(tmp_path: Path) -> None:
    stamp = datetime.now(UTC).isoformat()

    agy_file = tmp_path / "agy" / "transcript_full.jsonl"
    agy_file.parent.mkdir(parents=True)
    agy_rows = [
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": stamp,
            "step_index": 1,
            "content": sent_request(agy_file, "inbound-1", "first"),
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": stamp,
            "step_index": 2,
            "content": "MEIVA_DISPLAY_TO_USER\nanswer one",
        },
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": stamp,
            "step_index": 3,
            "content": sent_request(agy_file, "inbound-2", "second"),
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": stamp,
            "step_index": 4,
            "thinking": "only reasoning",
        },
        {
            "type": "ERROR_MESSAGE",
            "status": "DONE",
            "created_at": stamp,
            "step_index": 5,
            "error": "Individual quota reached.",
        },
    ]
    _ = agy_file.write_text("".join(json.dumps(row) + "\n" for row in agy_rows), encoding="utf-8")
    assert recorded_output_keys_in_file(
        Harness.ANTIGRAVITY.value,
        AntigravityRecordFile(agy_file),
        ["inbound-1", "inbound-2", "inbound-missing"],
    ) == frozenset({"inbound-1"})

    claude_file = tmp_path / "claude.jsonl"
    claude_rows = [
        {
            "type": "user",
            "uuid": key_uuid("inbound-10"),
            "promptId": "p1",
            "timestamp": stamp,
            "isSidechain": False,
            "sessionId": "s1",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": "q1"},
        },
        {
            "type": "assistant",
            "uuid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "timestamp": stamp,
            "isSidechain": False,
            "sessionId": "s1",
            "cwd": str(tmp_path),
            "message": {
                "id": "msg_1",
                "model": "claude-sonnet-5-5",
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nreplied"}],
            },
        },
        {
            "type": "user",
            "uuid": key_uuid("inbound-11"),
            "promptId": "p2",
            "timestamp": stamp,
            "isSidechain": False,
            "sessionId": "s1",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": "q2"},
        },
        {
            "type": "assistant",
            "uuid": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "timestamp": stamp,
            "isSidechain": False,
            "sessionId": "s1",
            "cwd": str(tmp_path),
            "message": {
                "id": "msg_2",
                "model": "claude-sonnet-5-5",
                "role": "assistant",
                "stop_reason": None,
                "content": [{"type": "thinking", "thinking": "just thinking"}],
            },
        },
    ]
    _ = claude_file.write_text(
        "".join(json.dumps(row) + "\n" for row in claude_rows), encoding="utf-8"
    )
    assert recorded_output_keys_in_file(
        Harness.CLAUDE_CODE.value,
        RecordFile(claude_file),
        ["inbound-10", "inbound-11"],
    ) == frozenset({"inbound-10"})

    codex_file = tmp_path / "codex.jsonl"
    codex_rows = [
        {
            "type": "event_msg",
            "timestamp": stamp,
            "payload": {
                "type": "item_completed",
                "turn_id": "t1",
                "started_at_ms": 1_700_000_000_000,
                "completed_at_ms": 1_700_000_000_100,
                "item": {
                    "type": "UserMessage",
                    "id": "u1",
                    "client_id": "inbound-20",
                    "content": [{"type": "text", "text": "q1"}],
                },
            },
        },
        {
            "type": "event_msg",
            "timestamp": stamp,
            "payload": {
                "type": "item_completed",
                "turn_id": "t1",
                "started_at_ms": 1_700_000_000_200,
                "completed_at_ms": 1_700_000_000_300,
                "item": {
                    "type": "AgentMessage",
                    "id": "a1",
                    "content": [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\ndone"}],
                },
            },
        },
        {
            "type": "event_msg",
            "timestamp": stamp,
            "payload": {
                "type": "item_completed",
                "turn_id": "t2",
                "started_at_ms": 1_700_000_001_000,
                "completed_at_ms": 1_700_000_001_100,
                "item": {
                    "type": "UserMessage",
                    "id": "u2",
                    "client_id": "inbound-21",
                    "content": [{"type": "text", "text": "q2"}],
                },
            },
        },
        {
            "type": "event_msg",
            "timestamp": stamp,
            "payload": {
                "type": "item_completed",
                "turn_id": "t2",
                "started_at_ms": 1_700_000_001_200,
                "completed_at_ms": 1_700_000_001_300,
                "item": {
                    "type": "Reasoning",
                    "id": "r2",
                    "summary_text": ["thinking"],
                    "raw_content": ["thinking"],
                },
            },
        },
    ]
    _ = codex_file.write_text(
        "".join(json.dumps(row) + "\n" for row in codex_rows), encoding="utf-8"
    )
    assert recorded_output_keys_in_file(
        Harness.CODEX.value,
        RecordFile(codex_file),
        ["inbound-20", "inbound-21"],
    ) == frozenset({"inbound-20"})


def test_tool_result_from_earlier_input_does_not_mark_steered_input_as_answered(
    tmp_path: Path,
) -> None:
    stamp = datetime.now(UTC).isoformat()

    agy_file = tmp_path / "agy-steer" / "transcript_full.jsonl"
    agy_file.parent.mkdir(parents=True)
    agy_rows = [
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": stamp,
            "step_index": 1,
            "content": sent_request(agy_file, "inbound-A", "run slow command"),
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": stamp,
            "step_index": 2,
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "sleep 60"}}],
        },
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": stamp,
            "step_index": 3,
            "content": sent_request(agy_file, "inbound-B", "steered follow-up"),
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "created_at": stamp,
            "step_index": 4,
            "content": "Command exited with code 0.",
        },
    ]
    _ = agy_file.write_text("".join(json.dumps(row) + "\n" for row in agy_rows), encoding="utf-8")
    assert recorded_output_keys_in_file(
        Harness.ANTIGRAVITY.value,
        AntigravityRecordFile(agy_file),
        ["inbound-A", "inbound-B"],
    ) == frozenset({"inbound-A"})

    claude_file = tmp_path / "claude-steer.jsonl"
    claude_rows = [
        {
            "type": "user",
            "uuid": key_uuid("inbound-A"),
            "promptId": "p1",
            "timestamp": stamp,
            "isSidechain": False,
            "sessionId": "s1",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": "run slow command"},
        },
        {
            "type": "assistant",
            "uuid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "timestamp": stamp,
            "isSidechain": False,
            "sessionId": "s1",
            "cwd": str(tmp_path),
            "message": {
                "id": "msg_1",
                "model": "claude-sonnet-5-5",
                "role": "assistant",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_slow_1",
                        "name": "Bash",
                        "input": {"command": "sleep 60"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "uuid": key_uuid("inbound-B"),
            "promptId": "p2",
            "timestamp": stamp,
            "isSidechain": False,
            "sessionId": "s1",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": "steered follow-up"},
        },
        {
            "type": "user",
            "uuid": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
            "promptId": "p1",
            "timestamp": stamp,
            "isSidechain": False,
            "sessionId": "s1",
            "cwd": str(tmp_path),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_slow_1",
                        "content": "done",
                        "is_error": False,
                    }
                ],
            },
        },
    ]
    _ = claude_file.write_text(
        "".join(json.dumps(row) + "\n" for row in claude_rows), encoding="utf-8"
    )
    assert recorded_output_keys_in_file(
        Harness.CLAUDE_CODE.value,
        RecordFile(claude_file),
        ["inbound-A", "inbound-B"],
    ) == frozenset({"inbound-A"})
