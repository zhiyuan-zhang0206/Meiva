import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import cast
from uuid import UUID, uuid5

import pytest

from base.agents.inbox.host_write import InboundRequest, NotHomeError, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER
from base.agents.runtime_events.host_provider_writer import (
    holds_provider_writer,
    provider_writer_pending,
)
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import clock_over, system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.external.host_agy_writer import HostAgyWriter
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
)
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
    ProjectionReader,
    record_evidence_factory,
)
from services.agent_runner.agent_host.invocation.external.resident_policy import ResidentPolicy
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.timeline_turn import (
    render_timeline_entry,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_store import has_published_reply
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HARNESS_HANDOFF_KIND,
    ExternalHarnessHandoff,
    HostTurnFailure,
    HostTurnInput,
    HostTurnNotSubmittedError,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import prove_codex_host_turn
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.settlement.cli_turns import (
    latest_cli_turn,
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _timeline_page(
    turns: HostTurnExecutor,
    *,
    after_id: int = 0,
    limit: int,
    replay_work: bool = False,
):
    cursor: int | None = None
    with turns.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        if after_id:
            match object_of(
                conn.execute(
                    "SELECT seq FROM agent_timeline_row WHERE inbox_id = ?", (after_id,)
                ).fetchone
            ):
                case (int() as seq,):
                    cursor = seq
                case _:
                    raise ValueError("Inbox has no stored timeline sequence")
    return tuple(
        entry
        for entry in ProjectionReader(turns.writes, now=turns.now).read_candidates(
            AGENT,
            cursor=cursor,
            descending=False,
            limit=limit,
            authorize=None,
            replay_work=replay_work,
        )
        if isinstance(entry, ProjectedTimelineEntry)
    )


def _activate(home: Path) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _configured(home: Path) -> tuple[HostLocalWrites, HostHarnessConfig]:
    writes = _activate(home)
    executable = _agy_executable(home)
    (home / "multi-step").touch()
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        home,
        {"HOME": str(home)},
        executable,
        home,
    )
    return writes, config


async def test_antigravity_publication_projects_each_sealed_planner_block(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(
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
    async with adapter.resident_scope():
        session_id = None
        for index, (intermediate, terminal, expected) in enumerate(cases):
            _ = (home / "reply-blocks.json").write_text(json.dumps([intermediate, terminal]))
            request = InboundRequest(
                AGENT,
                OriginPrincipal(f"agent:{OTHER_AGENT}"),
                OperationKey(f"input-{index}"),
                "chat",
                "repeated user input",
            )
            receipt = writes.accept(request).receipt
            record = await executor.run_next(AGENT)
            assert record is not None and record.status == HostTurnStatus.COMPLETED
            result = record.result
            assert result is not None
            session_id = session_id or result.session_id
            assert result.session_id == session_id
            await _assert_replayed_work(
                executor,
                record,
                expected,
                hidden=intermediate.startswith(HIDE_FROM_USER)
                or terminal.startswith(HIDE_FROM_USER),
            )
            reopened = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
            work = reopened.read_work_steps(AGENT, result, receipt.inbox_operation_id)
            if expected is None:
                assert result.reply_ref is None and record.publication_id is None
                assert work is not None and work[0] is None
            else:
                assert result.reply_ref == result.evidence_ref and record.publication_id is not None
                assert await reopened.read_reply(AGENT, result) == expected
                assert work is not None and work[0] == expected
                assert [item.source for item in work[1] if item.kind == "agent_code"] == [
                    "read_file"
                ]


async def _settle_agy_identity_turn(
    tmp_path: Path, principal: OriginPrincipal
) -> tuple[HostLocalWrites, HostHarnessConfig, int, int]:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    _ = (home / "reply-blocks.json").write_text(
        json.dumps([f"{HIDE_FROM_USER}\nprivate", f"{DISPLAY_TO_USER}\nanswer"])
    )
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)
    request = InboundRequest(AGENT, principal, OperationKey("agy-identity"), "chat", "fixture text")
    receipt = writes.accept(request).receipt
    async with adapter.resident_scope():
        record = await executor.run_next(AGENT)
    assert record is not None
    assert record.status is HostTurnStatus.COMPLETED
    assert record.result is not None
    assert record.publication_id is not None
    assert record.result.provider_turn_id == "agy:0"
    return writes, config, record.publication_id, receipt.inbox_id


async def _assert_agy_record_replay(
    writes: HostLocalWrites, config: HostHarnessConfig, inbox_id: int
) -> ProjectionReader:
    source = ExternalRecordSource("antigravity", config.provider_home, config.workspace)
    reader = ProjectionReader(
        writes,
        evidence=record_evidence_factory(
            lambda _agent, harness: {"antigravity": source}.get(harness)
        ),
        now=system_clock().now,
    )
    resolved = await reader.resolve_turn(
        AGENT,
        inbox_id,
        authorize=None,
        replay_work=True,
        need_reply=True,
        need_timestamp=True,
    )
    assert resolved.reply == "answer"
    assert not resolved.reply_unavailable
    assert resolved.work is not None
    assert resolved.work[0] == "answer"
    assert [item.source for item in resolved.work[1] if item.kind == "agent_code"] == ["read_file"]
    assert resolved.input_timestamp == "2026-12-12T12:00:00Z"
    return reader


async def _assert_agy_timeline_render(
    writes: HostLocalWrites,
    reader: ProjectionReader,
    principal: OriginPrincipal,
    publication_id: int,
) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DROP TABLE host_inbox_received")
    entries = tuple(
        item
        for item in reader.read_candidates(
            AGENT,
            cursor=None,
            descending=False,
            limit=10,
            authorize=None,
            replay_work=True,
        )
        if isinstance(item, ProjectedTimelineEntry)
    )
    assert len(entries) == 1
    entry = entries[0]
    assert entry.projected is not None
    assert entry.projected.publication_id == publication_id
    assert entry.reply_created_at is not None
    rendered = await render_timeline_entry(reader, AGENT, entry, principal, None)
    assert rendered["reply"] == "answer"
    assert rendered["input_created_at"] == "2026-12-12T12:00:00+00:00"
    assert rendered["reply_created_at"] is not None
    work_items = rendered["work_items"]
    assert isinstance(work_items, list)
    kinds = {item.get("kind") for item in cast(list[dict[str, object]], work_items)}
    assert {"agent_code", "code_output"}.issubset(kinds)


async def test_antigravity_settled_turn_replays_reply_work_and_timestamp_from_record(
    tmp_path: Path,
) -> None:
    principal = OriginPrincipal(f"agent:{OTHER_AGENT}")
    writes, config, publication_id, inbox_id = await _settle_agy_identity_turn(tmp_path, principal)
    reader = await _assert_agy_record_replay(writes, config, inbox_id)
    await _assert_agy_timeline_render(writes, reader, principal, publication_id)


@pytest.mark.parametrize("restart", [False, True])
async def test_antigravity_unsealed_stop_allows_the_next_input_in_the_same_session(
    tmp_path: Path, restart: bool
) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    (home / "multi-step").unlink()
    clock = clock_over(ManualTimers())
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now)

    def accept(text: str) -> int:
        request = InboundRequest(
            AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
        )
        return writes.accept(request).receipt.inbox_id

    async def run_followup(turns: HostTurnExecutor) -> None:
        next_turn = await turns.run_next(AGENT)
        assert next_turn is not None and next_turn.inbox_id == next_id
        assert next_turn.status is HostTurnStatus.COMPLETED and next_turn.result is not None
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
            assert holds_provider_writer(conn, writer=writer)
        (home / "unattributed").unlink()
        if not restart:
            await run_followup(executor)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not provider_writer_pending(conn)
    if restart:
        reopened = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
        turns = HostTurnExecutor(writes, reopened.run_turn, clock.now)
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
    turns: HostTurnExecutor, inbox_id: int, record: HostTurnRecord | None
) -> None:
    assert record is not None and record.inbox_id == inbox_id
    assert record.status is HostTurnStatus.FAILED
    assert record.failure_reason is HostTurnFailure.INTERRUPTED
    assert record.result is None and record.publication_id is None
    (entry,) = _timeline_page(turns, after_id=inbox_id - 1, limit=1)
    assert entry.turn == record and entry.timing is not None and entry.timing[1] is not None


async def test_antigravity_first_unsealed_stop_settles_interrupted(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    (home / "multi-step").unlink()
    (home / "unattributed").touch()
    clock = clock_over(ManualTimers())
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now)
    for text in ("first unsealed input", "queued input"):
        _ = writes.accept(
            InboundRequest(
                AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
            )
        )
    async with asyncio.timeout(10), adapter.resident_scope():
        first = await executor.run_next(AGENT)
        assert first is not None and first.status is HostTurnStatus.FAILED
        assert first.failure_reason is HostTurnFailure.INTERRUPTED
    transcript = next(home.glob("**/transcript_full.jsonl")).read_text()
    assert "first unsealed input" in transcript and "queued input" not in transcript


async def _assert_replayed_work(
    executor: HostTurnExecutor, record: HostTurnRecord, reply: str | None, *, hidden: bool
) -> None:
    (entry,) = _timeline_page(
        executor,
        after_id=record.inbox_id - 1,
        limit=1,
        replay_work=True,
    )
    assert entry.may_replay_work and entry.timing is not None and entry.timing[1] is not None
    replayed = await executor.replay_timeline_work(AGENT, record, authorize=lambda _state: None)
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
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(
        writes,
        adapter.run_turn,
        clock.now,
        adapter.read_reply,
        resolve_input_timestamp=adapter.read_input_timestamp,
    )
    sender = OriginPrincipal(f"agent:{OTHER_AGENT}")
    request = InboundRequest(AGENT, sender, OperationKey("legacy"), "chat", "fixture input")
    receipt = writes.accept(request).receipt
    (new,) = _timeline_page(executor, limit=1)
    assert new.received_at is not None and datetime.fromisoformat(new.received_at).tzinfo == UTC
    replay = writes.accept(request)
    assert not replay.inserted and replay.receipt == receipt
    assert _timeline_page(executor, limit=1) == (new,)

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DROP TABLE host_inbox_received")
    (legacy,) = _timeline_page(executor, limit=1)
    assert legacy.received_at is None and legacy.fact.receipt == receipt
    assert not writes.accept(request).inserted
    async with adapter.resident_scope():
        turn = await executor.run_next(AGENT)
    assert turn is not None and turn.status is HostTurnStatus.COMPLETED
    assert await executor.replay_input_timestamp(AGENT, turn) == "2026-12-12T12:00:00Z"
    assert turn.result is not None
    assert adapter.read_input_timestamp(AGENT, turn.result, "different-input") is None


def _agy_executable(home: Path) -> Path:
    fixture = Path(__file__).parents[1] / "provider/tests/host_agy_cli.py"
    executable = home / "agy"
    _ = executable.write_text(f"#!{sys.executable}\n{fixture.read_text(encoding='utf-8')}")
    executable.chmod(0o700)
    return executable


async def _complete_codex(home: Path, writes: HostLocalWrites) -> HostTurnResult:
    session, turn = str(UUID(int=10)), str(UUID(int=11))

    def accept_native_record(request: HostTurnInput) -> HostTurnResult:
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
        source = prove_codex_host_turn(
            home, session, turn, request.inbound.receipt.inbox_operation_id
        ).model_dump_json()
        return HostTurnResult(
            harness="codex",
            session_id=session,
            provider_turn_id=turn,
            evidence_ref=source,
            reply_ref=source,
        )

    async def execute(request: HostTurnInput) -> HostTurnResult:
        return accept_native_record(request)

    previous_config = HostHarnessConfig(
        Harness.CODEX, home, {"HOME": str(home)}, Path(sys.executable), home
    )
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: previous_config}, writes, clock=clock)
    previous = await HostTurnExecutor(writes, execute, clock.now, adapter.read_reply).run_next(
        AGENT
    )
    assert (
        previous is not None and previous.result is not None and previous.publication_id is not None
    )
    return previous.result


def _receive_peer_chat(writes: HostLocalWrites, content: str) -> None:
    _ = writes.accept(
        InboundRequest(
            AGENT,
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
        inbox_id=1,
        session_id=previous.session_id,
        provider_turn_id=previous.provider_turn_id,
        result_sha256=sha256(previous.model_dump_json().encode()).hexdigest(),
        alias=405,
    )
    clock = system_clock()
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        home,
        {"HOME": str(new_home)},
        _agy_executable(home),
        new_home,
        external_handoff=handoff,
    )
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)
    assert await executor.run_next(AGENT) is None
    assert not (new_home / "launches").exists()
    assert await adapter.read_reply(AGENT, previous) == "old answer"
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, 1)
        assert fact is not None and has_published_reply(conn, fact)
        _ = conn.execute("DELETE FROM host_inbox_received WHERE inbox_id = ?", (1,))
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
    rejected = HostHarnessAdapter({AGENT: rejected_config}, writes, clock=clock)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        pending = read_inbound_fact(conn, AGENT, 2)
    assert pending is not None
    with pytest.raises(HostTurnNotSubmittedError, match="outside the external handoff boundary"):
        _ = await rejected.run_turn(HostTurnInput(pending, previous))
    assert not (new_home / "launches").exists()

    async with adapter.resident_scope():
        switched = await executor.run_next(AGENT)
    assert switched is not None and switched.status is HostTurnStatus.COMPLETED
    assert switched.result is not None and switched.result.harness == "antigravity"
    opened = await adapter.read_reply(AGENT, switched.result)
    assert "an agent" in opened and "first new peer chat" in opened
    assert "old request" not in opened and "old answer" not in opened

    await _assert_reopened_session(writes, config, switched.result, previous)


async def _assert_reopened_session(
    writes: HostLocalWrites,
    config: HostHarnessConfig,
    switched: HostTurnResult,
    previous: HostTurnResult,
) -> None:
    clock = system_clock()
    reopened = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    _receive_peer_chat(writes, "after restart")
    new_executor = HostTurnExecutor(
        writes,
        reopened.run_turn,
        clock.now,
        reopened.read_reply,
        resolve_input_timestamp=reopened.read_input_timestamp,
    )
    async with reopened.resident_scope():
        resumed = await new_executor.run_next(AGENT)
    assert resumed is not None and resumed.status is HostTurnStatus.COMPLETED
    assert resumed.result is not None and resumed.result.session_id == switched.session_id
    assert resumed.result.session_id != previous.session_id
    assert await reopened.read_reply(AGENT, previous) == "old answer"
    reply = await reopened.read_reply(AGENT, resumed.result)
    assert reply.startswith("reply 2: ") and reply.endswith("\n\nafter restart\n</system_note>")
    (legacy,) = _timeline_page(new_executor, limit=1)
    assert legacy.projected is not None and legacy.received_at is None
    assert legacy.reply_created_at is not None
    assert datetime.fromisoformat(legacy.reply_created_at).utcoffset() == UTC.utcoffset(None)
    sources: dict[str, ExternalRecordSource] = {
        "antigravity": ExternalRecordSource("antigravity", config.provider_home, config.workspace)
    }
    codex_home = config.record_provider_home("codex")
    if codex_home is not None:
        sources["codex"] = ExternalRecordSource("codex", codex_home, config.workspace)
    reader = ProjectionReader(
        writes,
        evidence=record_evidence_factory(lambda _agent, harness: sources.get(harness)),
        now=clock.now,
    )
    resolved = await reader.resolve_turn(
        AGENT,
        legacy.fact.receipt.inbox_id,
        authorize=None,
        replay_work=False,
        need_reply=False,
        need_timestamp=True,
    )
    assert resolved.input_timestamp == "2026-12-12T00:00:00Z"
    assert reopened.read_input_timestamp(AGENT, previous, "unbound") is None


async def test_startup_recovery_retires_stale_provider_writer_and_admits_next_turn(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    first_req = InboundRequest(
        AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey("crashed"), "chat", "first"
    )
    second_req = InboundRequest(
        AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey("follow-up"), "chat", "next"
    )
    first = writes.accept(first_req).receipt
    _ = writes.accept(second_req).receipt

    handoff = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("system"),
            OperationKey("switch"),
            HARNESS_HANDOFF_KIND,
            "An Antigravity handoff letter",
        )
    ).receipt.inbox_id

    async def crash_mid_turn(turn: HostTurnInput) -> HostTurnResult:
        assert turn.handoff is not None and turn.handoff.receipt.inbox_id == handoff
        HostAgyWriter(writes, system_clock().now).reserve(
            AGENT, uuid5(AGENT, turn.inbound.receipt.inbox_operation_id)
        )
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            assert provider_writer_pending(conn)
            assert holds_provider_writer(
                conn, writer=uuid5(AGENT, turn.inbound.receipt.inbox_operation_id)
            )
        raise asyncio.CancelledError

    crashed_turns = HostTurnExecutor(
        writes, crash_mid_turn, system_clock().now, active_handoff=lambda _: (handoff, False)
    )
    with pytest.raises(asyncio.CancelledError):
        _ = await crashed_turns.run_next(AGENT)

    # Simulate daemon restart: turns.recover marks RUNNING -> RECONCILIATION_REQUIRED,
    # and recover_startup retires the dead-process writable host_provider_writer.
    _ = (home / "reply-blocks.json").write_text(
        json.dumps([f"{HIDE_FROM_USER}\nprivate", f"{DISPLAY_TO_USER}\nreply 1: next"])
    )
    restarted = HostHarnessAdapter(
        {AGENT: config},
        writes,
        clock=system_clock(),
    )

    async def run_next_with_pending_letter(turn: HostTurnInput) -> HostTurnResult:
        assert turn.handoff is not None and turn.handoff.receipt.inbox_id == handoff
        return await restarted.run_turn(turn)

    executor = HostTurnExecutor(
        writes,
        run_next_with_pending_letter,
        system_clock().now,
        restarted.read_reply,
        active_handoff=lambda _: (handoff, False),
    )
    recovered = executor.recover(AGENT)
    assert recovered is not None and recovered.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert recovered.failure_reason is HostTurnFailure.DAEMON_RESTART
    assert restarted.recover_startup(AGENT) is True
    assert restarted.recover_startup(AGENT) is False
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not provider_writer_pending(conn)

    # Unstick the Antigravity turn cleanly, then verify the queued turn admits without ProviderWriterOccupiedError.
    settled, session_id = await restarted.reconcile_agy_turn(
        AGENT,
        first.inbox_id,
        operator=f"operator:{CLUSTER}",
        decided_at=datetime(2026, 12, 16, tzinfo=UTC),
    )
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED
    assert session_id == "unconfirmed"
    executor.record_external_settlement(AGENT, settled)

    async with restarted.resident_scope():
        admitted = await executor.run_next(AGENT)
    assert admitted is not None and admitted.inbox_id == 2
    assert admitted.status is HostTurnStatus.COMPLETED
    assert admitted.result is not None
    assert await restarted.read_reply(AGENT, admitted.result) == "reply 1: next"


def test_startup_recovery_leaves_a_moved_agent_writer_fence_alone(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    HostAgyWriter(writes, system_clock().now).reserve(AGENT, uuid5(AGENT, "before-handoff"))
    record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
    restarted = HostHarnessAdapter(
        {AGENT: config},
        writes,
        clock=system_clock(),
    )
    with pytest.raises(NotHomeError):
        _ = restarted.recover_startup(AGENT)
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with closing(sqlite3.connect(database)) as conn:
        assert provider_writer_pending(conn)


async def test_an_idle_antigravity_process_closes_after_its_ttl_and_releases_its_writer(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    (home / "multi-step").unlink()
    clock = clock_over(ManualTimers())
    adapter = HostHarnessAdapter(
        {AGENT: config},
        writes,
        clock=clock,
        resident_policy=ResidentPolicy(idle_ttl_seconds=0.0),
    )
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now)
    sender = OriginPrincipal(f"agent:{OTHER_AGENT}")

    async def answered(text: str) -> HostTurnRecord:
        _ = writes.accept(InboundRequest(AGENT, sender, OperationKey(text), "chat", text))
        record = await executor.run_next(AGENT)
        assert record is not None and record.status is HostTurnStatus.COMPLETED, record
        return record

    async with asyncio.timeout(10), adapter.resident_scope():
        first = await answered("first input")
        await asyncio.sleep(0.01)
        await adapter.quiesce_frozen_residents()
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert not provider_writer_pending(conn), "the idle process released its writer"
        second = await answered("second input")
        assert first.result is not None and second.result is not None
        assert second.result.session_id == first.result.session_id
    assert len((home / "launches").read_text().splitlines()) == 2, "the next input reopened it"


async def test_a_turn_antigravity_runs_by_itself_is_one_cli_turn_after_its_inbox_row(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    (home / "multi-step").unlink()
    (home / "background").touch()
    clock = system_clock()
    observed: asyncio.Queue[int] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def observe(_agent: UUID, after: int, usage: tuple[object, ...]) -> None:
        assert usage == (), "Antigravity's own turn names no planner rows to price"
        _ = loop.call_soon_threadsafe(observed.put_nowait, after)

    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock, observe_cli_turn=observe)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)
    _ = writes.accept(
        InboundRequest(
            AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey("one"), "chat", "one"
        )
    )
    async with asyncio.timeout(10), adapter.resident_scope():
        first = await executor.run_next(AGENT)
        assert first is not None and first.status is HostTurnStatus.COMPLETED
        (home / "release-background").touch()
        after = await observed.get()
    assert after == first.inbox_id
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = latest_cli_turn(conn)
    assert turn is not None
    assert turn.after_inbox_id == first.inbox_id
    assert await adapter.read_reply(AGENT, turn.result) == "detached fixture reply"
    latest = _timeline_page(executor, after_id=0, limit=5)[-1]
    assert latest.projected is not None and latest.live is None, "no inbox row"
    assert first.result is not None
    assert latest.projected.result.provider_turn_id == first.result.provider_turn_id


@pytest.mark.parametrize("reopen", [False, True])
async def test_antigravity_checkpoint_refreshes_the_next_input(
    tmp_path: Path, reopen: bool
) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)

    async def send(text: str) -> None:
        _ = writes.accept(
            InboundRequest(
                AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
            )
        )
        result = await executor.run_next(AGENT)
        assert result is not None and result.status is HostTurnStatus.COMPLETED

    async with asyncio.timeout(10), adapter.resident_scope():
        await send("first")
        path = next(home.glob("**/transcript_full.jsonl"))
        with path.open("a", encoding="utf-8") as stream:
            _ = stream.write(
                json.dumps(
                    {
                        "step_index": len(path.read_text().splitlines()),
                        "type": "CHECKPOINT",
                        "status": "DONE",
                    }
                )
                + "\n"
            )
        if reopen:
            await adapter.retire(AGENT)
        await send("after checkpoint")
        if reopen:
            await adapter.retire(AGENT)
        await send("ordinary follow-up")

    inputs = [line for line in path.read_text().splitlines() if '"type": "USER_INPUT"' in line]
    assert [line.count("Notice from MMH (turn guidance)") for line in inputs] == [1, 1, 0]
    assert "The harness compacted its context." in inputs[1]
