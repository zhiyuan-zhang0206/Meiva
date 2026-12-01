from pathlib import Path
from typing import Literal
from uuid import uuid4

import psycopg
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import Database, create_agent
from base.events.live.projection import (
    ChatDelta,
    ChatStart,
    CodeDelta,
    CodeStart,
    ExecOutputChunk,
    ExecStart,
    ReasoningDelta,
    ReasoningStart,
    TimelineDraft,
)
from base.lm.harness import ReasoningDelta as HarnessReasoningDelta
from base.lm.harness import TextDelta, TurnOrigin, TurnStarted
from base.native_process.runtime_incarnation import RuntimeWriteLease
from base.native_process.turn_identity import HostedTurnResources, NativeTurn
from services.agent_runner.agent_host.runtime_timeline import TimelineScope, timeline_id
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts, NativeDrafts


async def _noop_stop(_verb: Literal["restart", "terminate"] | None) -> None:
    return None


def _native_writer() -> tuple[NativeDrafts, int, str]:
    agent = 42
    lease = RuntimeWriteLease(
        id=uuid4(),
        machine="unit-machine",
        harness="meiva",
        epoch=0,
        session_id=None,
        activation_version=1,
    )
    scope = TimelineScope(
        epoch=0, context_id=uuid4(), mode=UserDeliveryMode.NAIVE.value, reference_ready=True
    )
    resources = HostedTurnResources(native_turn=NativeTurn(agent, lease.id, 1, _noop_stop))
    return NativeDrafts(scope, lease, resources), agent, str(timeline_id(str(lease.id), "1"))


def test_native_drafts_emit_reasoning_code_exec_and_reply_kinds() -> None:
    writer, agent, turn = _native_writer()
    emitted: list[str] = []

    writer(ReasoningStart(agent_id=agent, item_id="1.0").model_dump_json(), emitted.append)
    writer(
        ReasoningDelta(agent_id=agent, item_id="1.0", content="plan").model_dump_json(),
        emitted.append,
    )
    writer(CodeStart(agent_id=agent, item_id="1.1").model_dump_json(), emitted.append)
    writer(
        CodeDelta(agent_id=agent, item_id="1.1", content="x = 1").model_dump_json(), emitted.append
    )
    writer(ExecStart(agent_id=agent, item_id="2.0").model_dump_json(), emitted.append)
    writer(
        ExecOutputChunk(
            agent_id=agent, item_id="2.0", content="", keepalive=True
        ).model_dump_json(),
        emitted.append,
    )
    writer(
        ExecOutputChunk(agent_id=agent, item_id="2.0", content="ok\n").model_dump_json(),
        emitted.append,
    )
    writer(ChatStart(agent_id=agent, item_id="3.0").model_dump_json(), emitted.append)
    writer(
        ChatDelta(agent_id=agent, item_id="3.0", content="done").model_dump_json(), emitted.append
    )

    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    assert [(d.kind, d.delta_seq, d.text, d.turn_id) for d in drafts] == [
        ("reasoning", "1", "", turn),
        ("reasoning", "2", "plan", turn),
        ("tool_call", "1", "", turn),
        ("tool_call", "2", "x = 1", turn),
        ("tool_result", "1", "", turn),
        ("tool_result", "2", "ok\n", turn),
        ("reply", "1", "done", turn),
    ]
    assert drafts[0].block_id == str(timeline_id(turn, "1.0"))
    assert drafts[2].block_id == str(timeline_id(turn, "1.1"))
    assert drafts[4].block_id == str(timeline_id(turn, "2.0"))
    assert drafts[6].block_id == str(timeline_id(turn, "3.0"))


def test_native_drafts_keepalive_bootstraps_unseen_exec_without_spam() -> None:
    writer, agent, _ = _native_writer()
    emitted: list[str] = []

    writer(
        ExecOutputChunk(
            agent_id=agent, item_id="4.0", content="", keepalive=True
        ).model_dump_json(),
        emitted.append,
    )
    writer(
        ExecOutputChunk(
            agent_id=agent, item_id="4.0", content="", keepalive=True
        ).model_dump_json(),
        emitted.append,
    )
    writer(
        ExecOutputChunk(agent_id=agent, item_id="4.0", content="line1\n").model_dump_json(),
        emitted.append,
    )

    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    assert [(d.kind, d.delta_seq, d.text) for d in drafts] == [
        ("tool_result", "1", ""),
        ("tool_result", "2", "line1\n"),
    ]


async def test_external_drafts_emit_reasoning_and_reply_without_null_block_collision(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    agent = create_agent(db_conn)
    machine = "draft-external-unit"
    session_id = str(uuid4())
    context = uuid4()
    record_file = tmp_path / "transcript_full.jsonl"
    _ = record_file.write_text('{"type":"USER_INPUT","status":"DONE"}\n', encoding="utf-8")
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness) VALUES (%s,'idling',%s,'antigravity')",
            (agent, machine),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,session_id,source_start,switched_by) "
            "VALUES (%s,0,'antigravity',%s,0,'birth')",
            (agent, session_id),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
            "VALUES (%s,0,%s,true)",
            (agent, context),
        )
    _ = insert(db_conn, agent)
    owner = await admit_hosted_runtime(aops_pool, agent, machine, uuid4(), db=database)
    assert owner is not None
    binding_id = uuid4()
    store = RecordStore(aops_pool)
    binding = BindingSpec(binding_id, agent, 0, session_id, "antigravity", machine, 0, 1)
    assert await store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(
                "record", session_id, record_file, "jsonl-v1", ZERO_CUT, ZERO_CUT, ZERO_CUT
            ),
        ),
        writer_closed=True,
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE runtime_source_watermarks SET seal_id=%s WHERE binding_id=%s",
            (uuid4(), binding_id),
        )

    emitted: list[str] = []
    observer = ExternalDrafts(aops_pool, owner, UserDeliveryMode.NAIVE, emitted.append, None)
    await observer.observe(TurnStarted("bridge-1", TurnOrigin.INPUT, ("in-1",), 1), session_id)
    await observer.observe(HarnessReasoningDelta("bridge-1", "thinking ", None), session_id)
    await observer.observe(TextDelta("bridge-1", "answer ", None), session_id)
    await observer.observe(HarnessReasoningDelta("bridge-1", "more", None), session_id)
    await observer.observe(TextDelta("bridge-1", "tail", None), session_id)

    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    assert [(d.kind, d.block_id, d.delta_seq, d.text) for d in drafts] == [
        ("reasoning", None, "1", "thinking "),
        ("reply", None, "1", "answer "),
        ("reasoning", None, "2", "more"),
        ("reply", None, "2", "tail"),
    ]
