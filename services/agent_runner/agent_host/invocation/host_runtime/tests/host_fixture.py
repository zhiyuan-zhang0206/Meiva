"""Delivery-service test facade and legacy record wrapper shared by harness tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from base.clock import Clock
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.host.boundary.untyped import object_sequence
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.external.host_harness_proofs import (
    HostHarnessProofs,
)
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
)
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
    ProjectionReader,
    record_evidence_factory,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
    PreviousTurn,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnInput,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import prove_codex_host_turn
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    write_projection,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_inputs,
)


def register_harness_process(
    sdk: HostSDKServer,
    claim: HostTurnInput,
    home: Path,
    pid: int,
    *,
    disabled: tuple[str, ...] = (),
) -> AbstractContextManager[None]:
    return sdk.register_harness_process(claim.inbound.receipt.agent, home, pid, disabled=disabled)


def _id_column(rows: Sequence[object]) -> frozenset[int]:
    ids: set[int] = set()
    for row in rows:
        match row:
            case (int() as value,):
                ids.add(value)
            case _:
                raise ValueError("Malformed inbox id row")
    return frozenset(ids)


class InertUserDelivery:
    """Serve route-only fixtures without an executing turn."""

    def request_cancel(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> HostTurnRecord:
        raise AssertionError("This route fixture does not run turns")

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        raise AssertionError("This route fixture does not project turns")


@dataclass(frozen=True, slots=True)
class DeliveredResult:
    harness: str
    session_id: str
    provider_turn_id: str
    evidence_ref: str
    reply_ref: str | None = None
    input_keys: tuple[str, ...] = ()


class DeliveredTurn:
    def __init__(self, inbox_id: int, operation_id: str, turn: ProjectedTurn) -> None:
        self.inbox_id = inbox_id
        self.inbox_operation_id = operation_id
        self.receipt_digest = "0" * 64
        self.publication_id = turn.publication_id
        self.projected = turn
        self.status = (
            HostTurnStatus.COMPLETED
            if turn.status is ProjectedTurnStatus.COMPLETED
            else HostTurnStatus.FAILED
        )
        self.failure_reason = (
            HostTurnFailure.INTERRUPTED
            if turn.failure_reason is ProjectedTurnFailure.INTERRUPTED
            or turn.status is ProjectedTurnStatus.INTERRUPTED
            else HostTurnFailure.EXECUTION_UNCERTAIN
            if turn.status is ProjectedTurnStatus.FAILED
            else None
        )
        self.result = (
            DeliveredResult(
                str(turn.result.harness),
                turn.result.session_id,
                turn.result.provider_turn_id,
                f"projected:{turn.turn_key}",
                (f"projected:{turn.turn_key}" if turn.publication_id is not None else None),
            )
            if turn.status is ProjectedTurnStatus.COMPLETED
            else None
        )


class DeliveryRun:
    def __init__(
        self,
        writes: HostLocalWrites,
        clock: Clock,
        adapter: HostHarnessAdapter,
        config: HostHarnessConfig,
        *,
        active_handoff: Callable[[UUID], tuple[int | None, bool]] | None = None,
    ) -> None:
        self.writes = writes
        self.clock = clock
        self.now = clock.now
        self.config = config
        self.adapter = adapter
        self.proofs = HostHarnessProofs({AGENT: config}, writes, clock=clock)
        self.finished = asyncio.Event()
        self.delivery = DeliveryService(
            writes,
            clock,
            adapter,
            profiles=lambda _agent, harness: RecordProfile(
                harness,  # pyright: ignore[reportArgumentType]
                provider_home=config.record_provider_home(harness),
                workspace=config.workspace,
            ),
            sender_lookup=lambda _agent: lambda _uuid: (None, None),
            active_handoff=active_handoff,
            on_turn_finished=self.finished.set,
        )
        self._seen: set[int] = set()
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            if conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_projected_turn_inputs'"
            ).fetchone():
                self._seen.update(
                    row[0]
                    for row in conn.execute(
                        "SELECT inbox_id FROM host_projected_turn_inputs"
                    ).fetchall()
                )
        self._active_handoff = active_handoff

    def _reader(self) -> ProjectionReader:
        sources: dict[str, ExternalRecordSource] = {}
        antigravity = self.config.record_provider_home("antigravity")
        if antigravity is not None:
            sources["antigravity"] = ExternalRecordSource(
                "antigravity", antigravity, self.config.workspace
            )
        codex = self.config.record_provider_home("codex")
        if codex is not None:
            sources["codex"] = ExternalRecordSource("codex", codex, self.config.workspace)
        return ProjectionReader(
            self.writes,
            evidence=record_evidence_factory(lambda _agent, harness: sources.get(harness)),
            now=self.now,
        )

    def _unseen(self) -> DeliveredTurn | None:
        pages = tuple(
            entry
            for entry in self._reader().read_candidates(
                AGENT,
                cursor=None,
                descending=False,
                limit=64,
                authorize=None,
                replay_work=False,
            )
            if isinstance(entry, ProjectedTimelineEntry) and entry.projected is not None
        )
        for entry in pages:
            turn = entry.projected
            assert turn is not None
            with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
                ids = list(read_projected_turn_inputs(conn, turn.turn_key))
            if not ids or all(i in self._seen for i in ids):
                continue
            primary = next(i for i in ids if i not in self._seen)
            self._seen.update(ids)
            with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
                fact = read_inbound_fact(conn, AGENT, primary)
            assert fact is not None
            return DeliveredTurn(primary, fact.receipt.inbox_operation_id, turn)
        return None

    def _pending(self) -> bool:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            projected: frozenset[int]
            if conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_projected_turn_inputs'"
            ).fetchone():
                projected = _id_column(
                    object_sequence(
                        conn.execute("SELECT inbox_id FROM host_projected_turn_inputs").fetchall()
                    )
                )
            else:
                projected = frozenset()
            legacy: frozenset[int]
            if conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_turns'"
            ).fetchone():
                legacy = _id_column(
                    object_sequence(conn.execute("SELECT inbox_id FROM host_turns").fetchall())
                )
            else:
                legacy = frozenset()
            rows = object_sequence(
                conn.execute("SELECT id, kind FROM host_inbox ORDER BY id").fetchall()
            )
        for row in rows:
            match row:
                case (int() as inbox_id, str() as kind):
                    pass
                case _:
                    raise ValueError("Malformed inbox row")
            if inbox_id in projected or inbox_id in legacy:
                continue
            if kind == "harness_handoff":
                if self._active_handoff is not None and self._active_handoff(AGENT)[0] == inbox_id:
                    return True
                continue
            if kind in ("chat", "quota_retry"):
                return True
        return False

    async def _run_pending(self) -> None:
        self.finished.clear()
        wake, stop = asyncio.Event(), asyncio.Event()
        wake.set()
        worker = asyncio.create_task(self.delivery.run_inbox(AGENT, wake, stop))
        try:
            await asyncio.wait_for(self.finished.wait(), timeout=10)
        finally:
            stop.set()
            wake.set()
            worker.cancel()
            _ = await asyncio.gather(worker, return_exceptions=True)

    async def run_next(self, agent: UUID) -> DeliveredTurn | None:
        assert agent == AGENT
        if (record := self._unseen()) is not None:
            return record
        if not self._pending():
            return None
        await self._run_pending()
        return self._unseen()

    async def replay_timeline_work(
        self,
        agent: UUID,
        record: DeliveredTurn,
        *,
        authorize: HostScopeCheck | None = None,
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        resolved = await self._reader().resolve_turn(
            agent,
            record.inbox_id,
            authorize=authorize,
            replay_work=True,
            need_reply=False,
            need_timestamp=False,
        )
        return resolved.work

    async def replay_input_timestamp(self, agent: UUID, record: DeliveredTurn) -> str | None:
        resolved = await self._reader().resolve_turn(
            agent,
            record.inbox_id,
            authorize=None,
            replay_work=False,
            need_reply=False,
            need_timestamp=True,
        )
        return resolved.input_timestamp

    async def read_reply(self, agent: UUID, record: DeliveredTurn) -> str | None:
        assert agent == AGENT
        return await self.delivery.read_reply(agent, record.inbox_id)


def harness_turn(fact: object, previous: PreviousTurn | None = None) -> HarnessTurn:

    if not isinstance(fact, HostInboundFact):
        raise TypeError("fact")
    return HarnessTurn(
        key=fact.receipt.inbox_operation_id,
        members=(fact,),
        previous=previous,
    )


async def complete_codex(home: Path, writes: HostLocalWrites) -> HostTurnResult:
    session, turn = str(UUID(int=10)), str(UUID(int=11))
    clock = system_clock()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        initial = read_inbound_fact(conn, AGENT, 1)
    assert initial is not None
    operation_id = initial.receipt.inbox_operation_id

    path = home / "sessions/2026/12/12" / f"rollout-fixture-{session}.jsonl"
    path.parent.mkdir(parents=True)
    scope = {"thread_id": session, "turn_id": turn}
    item_time = {"started_at_ms": 1797033600000, "completed_at_ms": 1797033600001}
    message_items = (
        {
            "type": "UserMessage",
            "id": "input",
            "client_id": operation_id,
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
        *({"type": "item_completed", **scope, **item_time, "item": item} for item in message_items),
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
    source = prove_codex_host_turn(home, session, turn, operation_id).model_dump_json()
    observation = TurnObservation(
        ProjectedTurnResult(harness="codex", session_id=session, provider_turn_id=turn),
        ProjectedTurnStatus.COMPLETED,
        (operation_id,),
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projection(
            conn,
            observation,
            profile=RecordProfile("codex", provider_home=home, workspace=home),
            now=clock.now(),
            has_reply=True,
            reply_mode="prefix",
        )
    return HostTurnResult(
        harness="codex",
        session_id=session,
        provider_turn_id=turn,
        evidence_ref=source,
        reply_ref=source,
    )


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def fixture_host(directory: Path) -> HostLocalWrites:
    (directory / str(AGENT)).mkdir()
    node = HostLocalNode(
        directory,
        directory / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        0,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _principal, agent: agent == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def submit_chat(writes: HostLocalWrites, content: str) -> int:
    key = UUID(bytes=blake2s(content.encode(), digest_size=16).digest(), version=4)
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{key}"),
            "chat",
            content,
        )
    ).receipt.inbox_id


def fixed_now() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def fixed_reply(text: str) -> HostTurnResult:
    return HostTurnResult(
        harness="claude_code",
        session_id="test-session",
        provider_turn_id=text,
        evidence_ref=f"verified-{text}",
        reply_ref=f"reply-{text}",
    )


class ProjectedDeliveredTurn:
    def __init__(self, inbox_id: int, operation_id: str, turn: ProjectedTurn) -> None:
        self.inbox_id = inbox_id
        self.inbox_operation_id = operation_id
        self.receipt_digest = "0" * 64
        self.result = turn.result
        self.publication_id = turn.publication_id
        self.failure_reason = (
            HostTurnFailure.INTERRUPTED
            if turn.failure_reason is ProjectedTurnFailure.INTERRUPTED
            or turn.status is ProjectedTurnStatus.INTERRUPTED
            else HostTurnFailure.EXECUTION_UNCERTAIN
            if turn.status is ProjectedTurnStatus.FAILED
            else None
        )
        self.status = (
            HostTurnStatus.COMPLETED
            if turn.status is ProjectedTurnStatus.COMPLETED
            else HostTurnStatus.FAILED
        )
