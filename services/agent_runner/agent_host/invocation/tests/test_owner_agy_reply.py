import asyncio
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid5

import pytest

from base.agents.inbox.owner_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER
from base.agents.runtime_events.owner_provider_writer import (
    holds_provider_writer,
    provider_writer_pending,
)
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import clock_over, system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from services.agent_runner.agent_host.invocation.external.owner_agy_background import (
    OwnerAgyBackground,
)
from services.agent_runner.agent_host.invocation.external.owner_harness import OwnerHarnessAdapter
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_store import has_published_reply
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    ExternalHarnessHandoff,
    OwnerTurnFailure,
    OwnerTurnInput,
    OwnerTurnNotSubmittedError,
    OwnerTurnRecord,
    OwnerTurnResult,
    OwnerTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import prove_codex_owner_turn
from services.agent_runner.agent_host.invocation.provider.owner_turn import OwnerHarnessConfig


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _activate(home: Path) -> OwnerLocalWrites:
    (home / str(AGENT)).mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = OwnerLocalNode(home, home / "node.db", log, "mini", False, 2, Lock())
    writes = OwnerLocalWrites(node, lambda _, target: target == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    return writes


def _configured(home: Path) -> tuple[OwnerLocalWrites, OwnerHarnessConfig]:
    writes = _activate(home)
    executable = _agy_executable(home)
    (home / "multi-step").touch()
    config = OwnerHarnessConfig(
        Harness.ANTIGRAVITY,
        home,
        {"HOME": str(home)},
        executable,
        home,
        user_delivery_mode="prefix",
    )
    return writes, config


async def test_antigravity_publication_projects_each_sealed_planner_block(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    clock = system_clock()
    adapter = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = OwnerTurnExecutor(
        writes,
        adapter.run_turn,
        clock.now,
        adapter.read_reply,
        resolve_work_steps=adapter.read_work_steps,
    )

    cases = (
        (f"{HIDE_FROM_USER}\nprivate", f"{DISPLAY_TO_USER}\r\nanswer", "answer"),
        (f"{DISPLAY_TO_USER}\nprogress", f"{HIDE_FROM_USER}\nprivate", "progress"),
        (f"{DISPLAY_TO_USER}\nprogress", "unmarked", "progress"),
        (f"{DISPLAY_TO_USER}\nprogress", f"{DISPLAY_TO_USER}\nanswer", "progress\nanswer"),
        (f"{HIDE_FROM_USER}\nprivate", f" {DISPLAY_TO_USER}  ", None),
        ("unmarked", DISPLAY_TO_USER[:-1], None),
    )
    session_id = None
    for index, (intermediate, terminal, expected) in enumerate(cases):
        _ = (home / "reply-blocks.json").write_text(json.dumps([intermediate, terminal]))
        request = InboundRequest(
            AGENT,
            0,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            OperationKey(f"input-{index}"),
            "chat",
            "repeated user input",
        )
        receipt = writes.accept(request).receipt
        record = await executor.run_next(AGENT)
        assert record is not None and record.status == OwnerTurnStatus.COMPLETED
        result = record.result
        assert result is not None
        session_id = session_id or result.session_id
        assert result.session_id == session_id
        await _assert_replayed_work(
            executor,
            record,
            expected,
            hidden=intermediate.startswith(HIDE_FROM_USER) or terminal.startswith(HIDE_FROM_USER),
        )
        reopened = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock)
        work = reopened.read_work_steps(AGENT, result, receipt.inbox_operation_id)
        if expected is None:
            assert result.reply_ref is None and record.publication_id is None
            assert work is not None and work[0] is None
        else:
            assert result.reply_ref == result.evidence_ref and record.publication_id is not None
            assert await reopened.read_reply(AGENT, result) == expected
            assert work is not None and work[0] == expected
            assert [item.source for item in work[1] if item.kind == "agent_code"] == ["read_file"]


@pytest.mark.parametrize("restart", [False, True])
async def test_antigravity_unsealed_stop_allows_the_next_input_in_the_same_session(
    tmp_path: Path, restart: bool
) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    (home / "multi-step").unlink()
    clock = clock_over(ManualTimers())
    background = OwnerAgyBackground(writes, clock.now, {AGENT: home})
    adapter = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock, background=background)
    executor = OwnerTurnExecutor(writes, adapter.run_turn, clock.now)

    def accept(text: str) -> int:
        request = InboundRequest(
            AGENT, 0, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
        )
        return writes.accept(request).receipt.inbox_id

    async def run_followup(turns: OwnerTurnExecutor) -> None:
        next_turn = await turns.run_next(AGENT)
        assert next_turn is not None and next_turn.inbox_id == next_id
        assert next_turn.status is OwnerTurnStatus.COMPLETED and next_turn.result is not None
        assert next_turn.result.session_id == first_result.session_id
        assert await turns.run_next(AGENT) is None

    async with asyncio.timeout(10), adapter.resident_scope():
        _ = accept("confirmed input")
        first = await executor.run_next(AGENT)
        assert first is not None and first.result is not None
        first_result = first.result
        writer = uuid5(AGENT, first.inbox_operation_id)
        (home / "unattributed").touch()
        missing_id = accept("input with missing projection")
        next_id = accept("next new input")
        _assert_unsealed_turn(executor, missing_id, await executor.run_next(AGENT))
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert holds_provider_writer(conn, writer=writer, generation=0)
        (home / "unattributed").unlink()
        if not restart:
            await run_followup(executor)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not provider_writer_pending(conn)
    if restart:
        reopened = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock, background=background)
        turns = OwnerTurnExecutor(writes, reopened.run_turn, clock.now)
        async with asyncio.timeout(10), reopened.resident_scope():
            await run_followup(turns)
    launches = (home / "launches").read_text().splitlines()
    assert len(launches) == (2 if restart else 1)
    transcript = next(home.glob("**/transcript_full.jsonl")).read_text()
    received = [line for line in transcript.splitlines() if '"type": "USER_INPUT"' in line]
    expected = ("confirmed input", "input with missing projection", "next new input")
    for row, text in zip(received, expected, strict=True):
        assert text in row


def _assert_unsealed_turn(
    turns: OwnerTurnExecutor, inbox_id: int, record: OwnerTurnRecord | None
) -> None:
    assert record is not None and record.inbox_id == inbox_id
    assert record.status is OwnerTurnStatus.FAILED
    assert record.failure_reason is OwnerTurnFailure.INTERRUPTED
    assert record.result is None and record.publication_id is None
    (entry,) = turns.read_page(AGENT, after_id=inbox_id - 1, limit=1)
    assert entry.turn == record and entry.timing is not None and entry.timing[1] is not None


async def test_antigravity_first_unsealed_stop_keeps_reconciliation_fence(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    (home / "multi-step").unlink()
    (home / "unattributed").touch()
    clock = clock_over(ManualTimers())
    adapter = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = OwnerTurnExecutor(writes, adapter.run_turn, clock.now)
    for text in ("first unsealed input", "queued input"):
        _ = writes.accept(
            InboundRequest(
                AGENT, 0, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
            )
        )
    async with asyncio.timeout(10):
        first = await executor.run_next(AGENT)
        assert first is not None and first.status is OwnerTurnStatus.RECONCILIATION_REQUIRED
        assert first.failure_reason is OwnerTurnFailure.EXECUTION_UNCERTAIN
        assert await executor.run_next(AGENT) is None
    transcript = next(home.glob("**/transcript_full.jsonl")).read_text()
    assert "first unsealed input" in transcript and "queued input" not in transcript


async def _assert_replayed_work(
    executor: OwnerTurnExecutor, record: OwnerTurnRecord, reply: str | None, *, hidden: bool
) -> None:
    (entry,) = executor.read_page(
        AGENT,
        after_id=record.inbox_id - 1,
        limit=1,
        current_generation_only=True,
    )
    assert entry.may_replay_work and entry.timing is not None and entry.timing[1] is not None
    replayed = await executor.replay_timeline_work(AGENT, record, authorize=lambda _, __: None)
    assert replayed is not None and replayed[0] == reply
    assert [
        item.payload for item in replayed[1] if item.kind == "agent_chat" and item.user_facing
    ] == ([] if reply is None else reply.splitlines())
    assert (
        any(
            item.kind == "agent_chat" and not item.user_facing and item.payload == "private"
            for item in replayed[1]
        )
        == hidden
    )


async def test_legacy_antigravity_timestamp_requires_a_bound_input(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    clock = system_clock()
    adapter = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = OwnerTurnExecutor(
        writes,
        adapter.run_turn,
        clock.now,
        adapter.read_reply,
        resolve_input_timestamp=adapter.read_input_timestamp,
    )
    sender = OriginPrincipal(f"agent:{OTHER_AGENT}")
    request = InboundRequest(AGENT, 0, sender, OperationKey("legacy"), "chat", "fixture input")
    receipt = writes.accept(request).receipt
    (new,) = executor.read_page(AGENT, limit=1)
    assert new.received_at is not None and datetime.fromisoformat(new.received_at).tzinfo == UTC
    replay = writes.accept(request)
    assert not replay.inserted and replay.receipt == receipt
    assert executor.read_page(AGENT, limit=1) == (new,)

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DROP TABLE owner_inbox_received")
    (legacy,) = executor.read_page(AGENT, limit=1)
    assert legacy.received_at is None and legacy.fact.receipt == receipt
    assert not writes.accept(request).inserted
    turn = await executor.run_next(AGENT)
    assert turn is not None and turn.status is OwnerTurnStatus.COMPLETED
    assert await executor.replay_input_timestamp(AGENT, turn) == "2026-12-12T12:00:00Z"
    assert turn.result is not None
    assert adapter.read_input_timestamp(AGENT, turn.result, "different-input") is None


def _agy_executable(home: Path) -> Path:
    fixture = Path(__file__).parents[1] / "provider/tests/owner_agy_cli.py"
    executable = home / "agy"
    _ = executable.write_text(f"#!{sys.executable}\n{fixture.read_text(encoding='utf-8')}")
    executable.chmod(0o700)
    return executable


async def _complete_codex(home: Path, writes: OwnerLocalWrites) -> OwnerTurnResult:
    session, turn = str(UUID(int=10)), str(UUID(int=11))

    def accept_native_record(request: OwnerTurnInput) -> OwnerTurnResult:
        path = home / "sessions/2026/12/12" / f"rollout-fixture-{session}.jsonl"
        path.parent.mkdir(parents=True)
        scope = {"thread_id": session, "turn_id": turn}
        item_time = {"started_at_ms": 1797033600000, "completed_at_ms": 1797033600001}
        message_items = (
            {
                "type": "UserMessage",
                "id": "input",
                "client_id": request.inbound.receipt.inbox_operation_id,
                "content": [{"type": "text", "text": "old request"}],
            },
            {"type": "Extension", "kind": "web.search", "id": "search", "query": "internal"},
            {
                "type": "AgentMessage",
                "id": "reply",
                "phase": "final_answer",
                "content": [{"type": "Text", "text": "old answer"}],
            },
        )
        payloads = (
            {
                "type": "task_started",
                "root_turn_id": turn,
                "turn_id": turn,
                "turn_attribution": {
                    "turn_id": turn,
                    "root_turn_id": turn,
                    "parent_turn_id": None,
                    "turn_trigger": None,
                },
            },
            *(
                {"type": "item_completed", **scope, **item_time, "item": item}
                for item in message_items
            ),
            {
                "type": "task_complete",
                "root_turn_id": turn,
                "turn_id": turn,
                "last_agent_message": "old answer",
            },
        )
        rows = [
            {"type": "session_meta", "payload": {"id": session}},
            *({"type": "event_msg", "payload": row} for row in payloads),
        ]
        _ = path.write_text(
            "".join(json.dumps({**row, "timestamp": "2026-12-12T00:00:00Z"}) + "\n" for row in rows)
        )
        source = prove_codex_owner_turn(
            home, session, turn, request.inbound.receipt.inbox_operation_id
        ).model_dump_json()
        return OwnerTurnResult(
            harness="codex",
            session_id=session,
            provider_turn_id=turn,
            evidence_ref=source,
            reply_ref=source,
        )

    async def execute(request: OwnerTurnInput) -> OwnerTurnResult:
        return accept_native_record(request)

    previous_config = OwnerHarnessConfig(
        Harness.CODEX, home, {"HOME": str(home)}, Path(sys.executable), home
    )
    clock = system_clock()
    adapter = OwnerHarnessAdapter({AGENT: previous_config}, writes, clock=clock)
    previous = await OwnerTurnExecutor(writes, execute, clock.now, adapter.read_reply).run_next(
        AGENT
    )
    assert (
        previous is not None and previous.result is not None and previous.publication_id is not None
    )
    return previous.result


def _receive_peer_chat(writes: OwnerLocalWrites, content: str) -> None:
    _ = writes.accept(
        InboundRequest(
            AGENT,
            0,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            OperationKey(content),
            "chat",
            content,
        )
    )


async def test_harness_handoff_keeps_public_history_and_accepts_the_first_peer_chat(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _activate(home)
    old_home, new_home = home / "codex", home / "agy-home"
    new_home.mkdir()
    _receive_peer_chat(writes, "old request")
    previous = await _complete_codex(old_home, writes)
    handoff = ExternalHarnessHandoff(
        from_harness="codex",
        from_provider_home=old_home,
        generation=0,
        inbox_id=1,
        session_id=previous.session_id,
        provider_turn_id=previous.provider_turn_id,
        result_sha256=sha256(previous.model_dump_json().encode()).hexdigest(),
        alias=405,
    )
    clock = system_clock()
    config = OwnerHarnessConfig(
        Harness.ANTIGRAVITY,
        home,
        {"HOME": str(new_home)},
        _agy_executable(home),
        new_home,
        external_handoff=handoff,
    )
    adapter = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = OwnerTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)
    assert await executor.run_next(AGENT) is None
    assert not (new_home / "launches").exists()
    assert await adapter.read_reply(AGENT, previous) == "old answer"
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, 1)
        assert fact is not None and has_published_reply(conn, fact, 0)
        _ = conn.execute("DELETE FROM owner_inbox_received WHERE inbox_id = ?", (1,))
    work = adapter.read_work_steps(AGENT, previous, fact.receipt.inbox_operation_id)
    assert work is not None and work[0] == "old answer"
    assert [item.source for item in work[1] if item.kind == "agent_code"] == ["web_search"]

    _receive_peer_chat(writes, "first new peer chat")
    rejected_config = replace(
        config,
        external_handoff=handoff.model_copy(
            update={"result_sha256": "0" * 64},
        ),
    )
    rejected = OwnerHarnessAdapter({AGENT: rejected_config}, writes, clock=clock)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        pending = read_inbound_fact(conn, AGENT, 2)
    assert pending is not None
    with pytest.raises(OwnerTurnNotSubmittedError, match="outside the external handoff boundary"):
        _ = await rejected.run_turn(OwnerTurnInput(pending, 0, previous))
    assert not (new_home / "launches").exists()

    switched = await executor.run_next(AGENT)
    assert switched is not None and switched.status is OwnerTurnStatus.COMPLETED
    assert switched.result is not None and switched.result.harness == "antigravity"
    opened = await adapter.read_reply(AGENT, switched.result)
    assert "Agent #405" in opened and "first new peer chat" in opened
    assert "old request" not in opened and "old answer" not in opened

    await _assert_reopened_session(writes, config, switched.result, previous)


async def _assert_reopened_session(
    writes: OwnerLocalWrites,
    config: OwnerHarnessConfig,
    switched: OwnerTurnResult,
    previous: OwnerTurnResult,
) -> None:
    clock = system_clock()
    reopened = OwnerHarnessAdapter({AGENT: config}, writes, clock=clock)
    _receive_peer_chat(writes, "after restart")
    new_executor = OwnerTurnExecutor(
        writes,
        reopened.run_turn,
        clock.now,
        reopened.read_reply,
        resolve_input_timestamp=reopened.read_input_timestamp,
    )
    resumed = await new_executor.run_next(AGENT)
    assert resumed is not None and resumed.status is OwnerTurnStatus.COMPLETED
    assert resumed.result is not None and resumed.result.session_id == switched.session_id
    assert resumed.result.session_id != previous.session_id
    assert await reopened.read_reply(AGENT, previous) == "old answer"
    assert await reopened.read_reply(AGENT, resumed.result) == "reply 2: after restart"
    (legacy,) = new_executor.read_page(AGENT, limit=1)
    assert legacy.turn is not None and legacy.received_at is None
    assert legacy.reply_created_at is not None
    assert datetime.fromisoformat(legacy.reply_created_at).utcoffset() == UTC.utcoffset(None)
    assert await new_executor.replay_input_timestamp(AGENT, legacy.turn) == "2026-12-12T00:00:00Z"
    assert reopened.read_input_timestamp(AGENT, previous, "unbound") is None
