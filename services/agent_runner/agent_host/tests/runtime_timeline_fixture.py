import asyncio
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from json import dumps
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import psycopg
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import ChannelVersions, empty_checkpoint
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime, settle_and_stamp_turn
from agent.runtime.native.seal import NATIVE_TIMELINE_TURN
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.messages.harness_input_key import row_input_key
from base.agents.runtime_events.boundaries import turn_event
from base.agents.runtime_events.live_drafts import read_live_drafts
from base.agents.runtime_events.model import SealBatch
from base.agents.runtime_events.timing import MAX_TIMELINE_OBSERVATIONS, ObservationLedger
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import clock_at, system_clock
from base.db import Database
from base.db.transaction import async_write_transaction
from base.events.live.bus import EventBus
from base.events.live.projection import ChatDelta, ChatStart, TimelineDraft, TimelineHead
from base.lm.harness import (
    ReasoningDelta as HarnessReasoningDelta,
)
from base.lm.harness import (
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.lm.harness.antigravity.transcript.input_store import text_sha256
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.turn_identity import HostedTurnResources, NativeTurn
from base.paths import harness_sessions_dir
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.runtime_timeline import (
    NativeTimelineSeal,
    PendingTurnEnds,
    active_scope,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    PreparedSource,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts, NativeDrafts
from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter
from services.agent_runner.agent_host.timeline.turn_wiring import build_turn_live_wiring

Runtime = Literal["meiva", "codex", "claude_code", "antigravity"]

_MODE = UserDeliveryMode.SDK
_DRAFT = "Matrix draft prefix"
_LATE = "Matrix late draft"
_PROVIDER_TURN = "matrix-provider-turn"
_LIVE_TURN = "turn-1"
_GENERATION = 1
_RECORD_BUDGET = ReadBudget(max_bytes=128 * 1024, max_rows=256, max_prefix_bytes=128 * 1024)


def in_runtime_loop[T](operation: Coroutine[object, object, T]) -> T:
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, operation).result(timeout=30)


@dataclass(frozen=True)
class MatrixTurn:
    database: Database
    dsn: str
    agent: int
    harness: Runtime
    home: Path
    machine: str
    context: UUID
    session: str | None

    @property
    def reply(self) -> str:
        return f"Matrix confirmed reply for {self.harness}"

    @classmethod
    def prepare(
        cls, database: Database, dsn: str, agent: int, harness: Runtime, home: Path
    ) -> "MatrixTurn":
        session = None if harness == "meiva" else str(uuid4())
        context = uuid4()
        with psycopg.connect(dsn) as conn:
            row = conn.execute(
                "UPDATE agents_meta SET harness=%s WHERE id=%s RETURNING machine", (harness, agent)
            ).fetchone()
            assert row and isinstance(row[0], str)
            machine = row[0]
            _ = conn.execute(
                """
                INSERT INTO agent_harness_epochs
                    (agent_id,seq,harness,session_id,source_start,switched_by)
                VALUES (%s,0,%s,%s,0,'birth')
                ON CONFLICT (agent_id,seq) DO UPDATE SET harness=EXCLUDED.harness,
                    session_id=EXCLUDED.session_id,source_start=EXCLUDED.source_start
                """,
                (agent, harness, session),
            )
            _ = conn.execute(
                "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
                "VALUES (%s,0,%s,true) "
                "ON CONFLICT (agent_id) DO UPDATE SET epoch=EXCLUDED.epoch, "
                "context_id=EXCLUDED.context_id, active=EXCLUDED.active, last_seq=0",
                (agent, context),
            )
        return cls(database, dsn, agent, harness, home, machine, context, session)

    async def start(self, *, seal_input: bool = False) -> "StartedTurn":
        host = uuid4()
        async with AsyncConnectionPool[AsyncConnection](
            self.dsn, min_size=0, max_size=2, open=False
        ) as pool:
            async with pool.connection() as conn:
                claimed = await (
                    await conn.execute(
                        "INSERT INTO inbound_messages (agent_id, content, kind, source, status, "
                        "claimed_at, payload) VALUES (%s, 'Matrix admission', 'chat', 'user', "
                        "'claimed', statement_timestamp(), "
                        "jsonb_build_object('native_claim_lease', %s::text)) RETURNING id",
                        (self.agent, str(host)),
                    )
                ).fetchone()
            assert claimed is not None
            try:
                owner = await admit_hosted_runtime(
                    pool, self.agent, self.machine, host, db=self.database
                )
            finally:
                async with pool.connection() as conn:
                    _ = await conn.execute("DELETE FROM inbound_messages WHERE id=%s", claimed)
            assert owner is not None and owner.write_lease is not None
            if self.session is None:
                drafts = await self._open_native(pool, owner)
            else:
                drafts = await self._open_external(pool, owner, self.session, seal_input=seal_input)
        reply_drafts = [
            draft
            for draft in map(TimelineDraft.model_validate_json, drafts)
            if draft.kind == "reply"
        ]
        first, delayed = reply_drafts
        return StartedTurn(self, owner, first, delayed)

    async def _open_native(self, pool: AsyncConnectionPool, owner: RuntimeIncarnation) -> list[str]:
        lease = owner.write_lease
        assert lease is not None
        turn = timeline_id(str(lease.id), "1")
        opened_at = datetime(2026, 12, 4, 5, 0, tzinfo=UTC)
        head = await NativeTimelineSeal(pool)(
            owner,
            SealBatch(
                epoch=0,
                context_id=self.context,
                events=(
                    turn_event(self.agent, 0, self.context, turn, boundary="opened", at=opened_at),
                ),
            ),
        )
        assert head == 1
        async with pool.connection() as conn:
            scope = await active_scope(conn, self.agent, _MODE)
        assert scope is not None

        async def no_stop(_verb: Literal["restart"] | None) -> None:
            return None

        writer = NativeDrafts(
            scope,
            lease,
            HostedTurnResources(
                native_turn=NativeTurn(self.agent, lease.id, 1, no_stop, started_at=opened_at)
            ),
            clock=clock_at(opened_at),
        )
        payloads: list[str] = []
        writer(ChatStart(agent_id=self.agent, item_id="0.0").model_dump_json(), payloads.append)
        for fragment in (_DRAFT, _LATE):
            writer(
                ChatDelta(agent_id=self.agent, item_id="0.0", content=fragment).model_dump_json(),
                payloads.append,
            )
        return payloads

    async def _open_external(
        self,
        pool: AsyncConnectionPool,
        owner: RuntimeIncarnation,
        session: str,
        *,
        seal_input: bool,
    ) -> list[str]:
        record = self._record_path(session)
        record.parent.mkdir(parents=True, exist_ok=True)
        inbound_id = self._record_input()
        key = row_input_key(inbound_id, None)
        row, opening, _, block = self._record_rows(key)
        _append_rows(record, row)
        FileSessionRegistry(harness_sessions_dir(home=self.home)).save(
            SessionRecord(
                self.agent,
                session,
                str(record.parent),
                "matrix-model",
                _STAMP,
                _STAMP,
                self.harness,
                _GENERATION,
            )
        )
        recovery = _record_recovery(pool)
        binding = BindingSpec(
            uuid4(), self.agent, 0, session, self.harness, self.machine, 0, _GENERATION
        )
        assert await recovery.store.register(
            owner,
            binding,
            sources=(
                SourceRegistration(
                    "record", session, record, "jsonl-v1", ZERO_CUT, ZERO_CUT, ZERO_CUT
                ),
            ),
            writer_closed=True,
        )
        await _seal_record(recovery, owner, self.machine)
        if self.harness == "antigravity":
            opening["content"] = _agy_legacy_input(key, _INPUT)
        _append_rows(record, opening)
        payloads: list[str] = []
        observer = ExternalDrafts(pool, owner, _MODE, payloads.append, None, clock=system_clock())
        if seal_input:
            async with async_write_transaction(pool) as conn:
                _ = await lock_runtime_writer(conn, owner)
                _ = await observer.seal_external_input_pickup(conn, (inbound_id,), "live")
        await observer.observe(
            TurnStarted(
                _LIVE_TURN,
                TurnOrigin.INPUT,
                (key,),
                _GENERATION,
                provider_turn_id=_PROVIDER_TURN if self.harness == "codex" else None,
            ),
            session,
        )
        for fragment in (_DRAFT, _LATE):
            await observer.observe(TextDelta(_LIVE_TURN, fragment, block), session)
        return payloads

    def _record_input(self) -> int:
        with psycopg.connect(self.dsn) as conn:
            row = conn.execute(
                """
                INSERT INTO inbound_messages (agent_id,content,source,status,created_at,claimed_at)
                VALUES (%s,%s,'user','done',%s,%s)
                RETURNING id
                """,
                (self.agent, _INPUT, _STAMP, _STAMP),
            ).fetchone()
            assert row is not None and isinstance(row[0], int)
            return row[0]

    def _record_path(self, session: str) -> Path:
        provider_home = self.home / "provider-records"
        match self.harness:
            case "codex":
                return provider_home / f".codex/sessions/2026/11/30/rollout-{session}.jsonl"
            case "claude_code":
                return provider_home / f".claude/projects/matrix/{session}.jsonl"
            case "antigravity":
                return (
                    provider_home
                    / f".gemini/antigravity-cli/brain/{session}/.system_generated/logs/transcript_full.jsonl"
                )
            case _:
                raise ValueError("Native stores checkpoints")

    def _record_rows(
        self,
        key: str = "",
    ) -> tuple[dict[str, object], dict[str, object], dict[str, object], str | None]:
        match self.harness:
            case "codex":
                return _codex_rows(self.reply, key)
            case "claude_code":
                return _claude_rows(self.reply, wire_id(self.harness, key))
            case "antigravity":
                return _antigravity_rows(self.reply)
            case _:
                raise ValueError("Native stores checkpoints")


@dataclass(frozen=True)
class StartedTurn:
    source: MatrixTurn
    owner: RuntimeIncarnation
    first: TimelineDraft
    delayed: TimelineDraft

    async def crash_external(self, bus: EventBus, error: Exception, *, late_record: bool) -> None:
        source = self.source
        session = source.session
        assert session is not None
        async with AsyncConnectionPool[AsyncConnection](
            source.dsn, min_size=0, max_size=2, open=False
        ) as pool:

            async def publish_head(agent_id: int, head: int) -> None:
                event = TimelineHead(agent_id=agent_id, head_seq=str(head), freshness="fresh")
                _ = await bus.publish_best_effort(event.model_dump_json())

            async def ingest(_settled: object) -> bool:
                return True

            live = await build_turn_live_wiring(
                control_pool=pool,
                incarnation=self.owner,
                resources=None,
                harness=Harness(source.harness),
                delivery_mode=_MODE,
                bus=bus,
                clock=system_clock(),
                observations=ObservationLedger(MAX_TIMELINE_OBSERVATIONS),
                pending_ends=PendingTurnEnds(),
                ingest=ingest,
                publish_timeline_head=publish_head,
            )
            assert live.external_drafts is not None
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT id FROM inbound_messages WHERE agent_id=%s AND content=%s",
                        (source.agent, _INPUT),
                    )
                ).fetchone()
                assert row is not None and isinstance(row[0], int)
            key = row_input_key(row[0], None)
            _append_rows(
                source._record_path(session),
                {
                    "type": "assistant",
                    "uuid": str(uuid4()),
                    "timestamp": datetime.now(UTC).isoformat(),
                    "message": {
                        "id": "failure-work",
                        "role": "assistant",
                        "model": "claude",
                        "content": [
                            {"type": "thinking", "thinking": "Checking the input before failure"},
                            {
                                "type": "tool_use",
                                "id": "failure-call",
                                "name": "Bash",
                                "input": {"command": "printf fixture-work"},
                            },
                        ],
                    },
                },
            )
            recovery = _record_recovery(pool)
            try:
                async with live.lifetime():
                    await live.external_drafts.observe(
                        TurnStarted(_LIVE_TURN, TurnOrigin.INPUT, (key,), _GENERATION), session
                    )
                    await live.external_drafts.observe(
                        HarnessReasoningDelta(
                            _LIVE_TURN, "Checking the input before failure", "failure-work:0"
                        ),
                        session,
                    )
                    await live.external_drafts.observe(
                        ToolUse(
                            _LIVE_TURN,
                            "failure-call",
                            "Bash",
                            {"command": "printf fixture-work"},
                            block="failure-work:1",
                        ),
                        session,
                    )
                    live.close_open_blocks()
                    if not late_record:
                        await _seal_record(recovery, self.owner, source.machine)
                    raise error
            finally:
                settled = await settle_and_stamp_turn(
                    pool, self.owner, bus=bus, exited=False, crashed=True, fatal_reason=str(error)
                )
                assert settled.settled and settled.stamp is not None and settled.stamp.applied
                if late_record:
                    await _seal_record(recovery, self.owner, source.machine)
                    async with pool.connection() as conn:
                        scope = await (
                            await conn.execute(
                                "SELECT last_seq FROM agent_runtime_streams WHERE agent_id=%s",
                                (source.agent,),
                            )
                        ).fetchone()
                    assert scope is not None and isinstance(scope[0], int)
                    await publish_head(source.agent, scope[0])

    async def confirm(self) -> None:
        source = self.source
        async with AsyncConnectionPool[AsyncConnection](
            source.dsn, min_size=0, max_size=2, open=False
        ) as pool:
            if source.session is None:
                await self._checkpoint(pool)
            else:
                recovery = _record_recovery(pool)
                await _seal_record(recovery, self.owner, source.machine)
                _append_rows(source._record_path(source.session), source._record_rows()[2])
                await _seal_record(recovery, self.owner, source.machine)

    async def stream_mid_turn_live(
        self,
        bus: EventBus,
        *,
        bridge_turn: str,
        input_key: str,
        thought: str,
        command: str,
        output: str,
        reply: str,
    ) -> list[str]:
        session = self.source.session
        assert session is not None
        published: list[str] = []
        async with AsyncConnectionPool[AsyncConnection](
            self.source.dsn, min_size=0, max_size=2, open=False
        ) as pool:
            observer = ExternalDrafts(
                pool, self.owner, _MODE, published.append, None, bus=bus, clock=system_clock()
            )
            await observer.observe(
                TurnStarted(bridge_turn, TurnOrigin.INPUT, (input_key,), _GENERATION), session
            )
            await observer.observe(HarnessReasoningDelta(bridge_turn, thought, None), session)
            await observer.observe(
                ToolUse(bridge_turn, "e2e-tool-1", "run_command", {"CommandLine": command}),
                session,
            )
            await observer.observe(ToolResult(bridge_turn, "e2e-tool-1", False, output), session)
            await observer.observe(TextDelta(bridge_turn, reply, None), session)
            async with asyncio.timeout(3):
                while True:
                    snapshot = await read_live_drafts(bus, self.source.agent)
                    if snapshot is not None and any(
                        block.text == reply for block in snapshot.blocks
                    ):
                        return published
                    await asyncio.sleep(0.01)

    async def seal_and_close_live(
        self, bus: EventBus, *, bridge_turn: str, input_key: str, input_text: str
    ) -> str:
        session = self.source.session
        assert session is not None
        record = self.source._record_path(session)
        confirmed_reply = f"Confirmed reply after live stream ({self.source.harness})"
        _append_rows(
            record,
            {
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _STAMP,
                "content": _agy_legacy_input(input_key, input_text),
            },
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _STAMP,
                "content": confirmed_reply,
            },
        )
        async with AsyncConnectionPool[AsyncConnection](
            self.source.dsn, min_size=0, max_size=2, open=False
        ) as pool:
            observer = ExternalDrafts(
                pool, self.owner, _MODE, lambda _payload: None, None, bus=bus, clock=system_clock()
            )
            await observer.observe(
                TurnStarted(bridge_turn, TurnOrigin.INPUT, (input_key,), _GENERATION), session
            )
            await observer.observe(
                TurnCompleted(
                    turn_id=bridge_turn,
                    session_id=session,
                    text=confirmed_reply,
                    subtype="success",
                    is_error=False,
                    interrupted=False,
                    stop_reason="end_turn",
                    num_turns=1,
                    duration_ms=50,
                    usage=Usage(),
                    cost_usd=None,
                    cumulative_cost_usd=None,
                    permission_denials=(),
                    generation=_GENERATION,
                ),
                session,
            )
            recovery = _record_recovery(pool)
            await _seal_record(recovery, self.owner, self.source.machine)
            await observer.finish(force=True)
        return confirmed_reply

    async def _checkpoint(self, pool: AsyncConnectionPool) -> None:
        source = self.source
        writer = await build_checkpointer(
            pool,
            checkpoint_interval=1,
            expected_owner=self.owner.owner,
            stage_timeline=NativeTimelineWriter(_MODE, system_clock().now),
        )
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"]["messages"] = [
            AIMessage(id="matrix-reply", content=self.source.reply)
        ]
        versions: ChannelVersions = {"messages": "1"}
        checkpoint["channel_versions"].update(versions)
        config = bind_checkpoint_incarnation(
            {
                "configurable": {
                    "thread_id": str(source.agent),
                    "checkpoint_ns": "",
                    NATIVE_TIMELINE_TURN: 1,
                }
            },
            self.owner,
        )
        _ = await writer.aput(config, checkpoint, {"source": "loop", "step": 1}, versions)


def _agy_legacy_input(key: str, text: str) -> str:
    return f"<USER_REQUEST>\n<!-- meiva-input:{text_sha256(key)} -->\n{text}\n</USER_REQUEST>"


def _record_recovery(pool: AsyncConnectionPool) -> RecordRecovery:
    return RecordRecovery(
        RecordStore(pool, produce_timeline=RecordTimeline(_MODE, UnreadRows())),
        budget=_RECORD_BUDGET,
        scan_limit=10,
        check_interval_s=0.0,
    )


async def _seal_record(recovery: RecordRecovery, owner: RuntimeIncarnation, machine: str) -> None:
    (prepared,) = await recovery.prepare(owner, machine)
    assert await recovery.store.seal(owner, prepared, uuid4(), reduce=_reduce_no_wakes)


async def _reduce_no_wakes(
    _conn: AsyncConnection, _source: PreparedSource, _facts: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    return ()


def _append_rows(path: Path, *rows: dict[str, object]) -> None:
    with path.open("ab") as file:
        for row in rows:
            _ = file.write(dumps(row).encode() + b"\n")


_STAMP = datetime(2026, 11, 30, 12, tzinfo=UTC).isoformat()
_STAMP_MS = 1796040000000
_INPUT = "Matrix input"


def _codex_rows(
    text: str,
    key: str,
) -> tuple[dict[str, object], dict[str, object], dict[str, object], str]:
    block = "msg-matrix-codex"
    return (
        {"type": "session_meta", "payload": {"history_mode": "paginated"}},
        {
            "timestamp": _STAMP,
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": _PROVIDER_TURN,
                "started_at_ms": _STAMP_MS,
                "completed_at_ms": _STAMP_MS,
                "item": {
                    "type": "UserMessage",
                    "id": "matrix-user",
                    "client_id": key,
                    "content": [{"type": "text", "text": _INPUT}],
                },
            },
        },
        {
            "timestamp": _STAMP,
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": _PROVIDER_TURN,
                "started_at_ms": _STAMP_MS,
                "completed_at_ms": _STAMP_MS,
                "item": {
                    "type": "AgentMessage",
                    "id": block,
                    "content": [{"type": "Text", "text": text}],
                },
            },
        },
        block,
    )


def _claude_rows(
    text: str,
    input_id: str,
) -> tuple[dict[str, object], dict[str, object], dict[str, object], str]:
    message = "msg-matrix-claude"
    return (
        {"type": "last-prompt"},
        {
            "type": "user",
            "uuid": input_id,
            "timestamp": _STAMP,
            "promptId": _PROVIDER_TURN,
            "message": {"role": "user", "content": _INPUT},
        },
        {
            "type": "assistant",
            "uuid": "matrix-assistant",
            "timestamp": _STAMP,
            "apiBlockIndex": 0,
            "message": {
                "id": message,
                "role": "assistant",
                "model": "claude",
                "content": [{"type": "text", "text": text}],
            },
        },
        f"{message}:0",
    )


def _antigravity_rows(
    text: str,
) -> tuple[dict[str, object], dict[str, object], dict[str, object], None]:
    return (
        {"type": "PLANNER_RESPONSE", "status": "GENERATING", "created_at": _STAMP},
        {"type": "USER_INPUT", "status": "DONE", "created_at": _STAMP, "content": _INPUT},
        {"type": "PLANNER_RESPONSE", "status": "DONE", "created_at": _STAMP, "content": text},
        None,
    )
