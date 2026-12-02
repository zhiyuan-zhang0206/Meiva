from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from base.agents.incarnation.write_lease import lock_runtime_writer
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.events.live.projection import (
    EVENT_ADAPTER,
    ChatDelta,
    ChatStart,
    CodeDelta,
    CodeStart,
    ExecOutputChunk,
    ExecStart,
    ReasoningDelta,
    ReasoningStart,
    TimelineDraft,
    TimelineDraftKind,
)
from base.lm.harness import (
    BridgeEvent,
    TextDelta,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
)
from base.lm.harness import ReasoningDelta as HarnessReasoningDelta
from base.log import logger
from base.native_process.runtime_incarnation import (
    RuntimeIncarnation,
    RuntimeWriteLease,
    StaleIncarnationError,
)
from base.native_process.turn_identity import HostedTurnResources
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    active_scope,
    append_batches,
    external_input_turn_id,
    external_timeline_origin,
    timeline_id,
    turn_event,
)
from services.agent_runner.agent_host.scheduling.record_recovery.host_recovery import (
    HostRecordRecovery,
)
from services.agent_runner.agent_host.scheduling.record_recovery.mid_turn import MidTurnRecovery

_MAX_DRAFT_BLOCKS = 128


class NativeDrafts:
    def __init__(
        self, scope: TimelineScope, lease: RuntimeWriteLease, resources: HostedTurnResources
    ) -> None:
        self._scope = scope
        self._lease = lease
        self._resources = resources
        self._turn: int | None = None
        self._deltas: dict[str, tuple[TimelineDraftKind, int]] = {}

    def __call__(self, payload: str, enqueue: Callable[[str], None]) -> None:
        current = self._resources.native_turn
        if current is None:
            return
        if self._turn != current.turn:
            self._turn = current.turn
            self._deltas.clear()
        try:
            event = EVENT_ADAPTER.validate_json(payload)
        except ValidationError:
            return
        turn = timeline_id(str(self._lease.id), str(current.turn))
        if isinstance(event, ChatStart):
            self._register(event.item_id, "reply")
            return
        if isinstance(event, ReasoningStart):
            self._start_block(event.agent_id, turn, event.item_id, "reasoning", enqueue)
            return
        if isinstance(event, CodeStart):
            self._start_block(event.agent_id, turn, event.item_id, "tool_call", enqueue)
            return
        if isinstance(event, ExecStart):
            self._start_block(event.agent_id, turn, event.item_id, "tool_result", enqueue)
            return
        if isinstance(event, ChatDelta):
            self._emit_text(event.agent_id, turn, event.item_id, "reply", event.content, enqueue)
            return
        if isinstance(event, ReasoningDelta):
            self._emit_text(
                event.agent_id, turn, event.item_id, "reasoning", event.content, enqueue
            )
            return
        if isinstance(event, CodeDelta):
            self._emit_text(
                event.agent_id, turn, event.item_id, "tool_call", event.content, enqueue
            )
            return
        if isinstance(event, ExecOutputChunk):
            if event.keepalive:
                if event.item_id not in self._deltas:
                    self._start_block(event.agent_id, turn, event.item_id, "tool_result", enqueue)
                return
            self._emit_text(
                event.agent_id, turn, event.item_id, "tool_result", event.content, enqueue
            )

    def _register(self, item_id: str, kind: TimelineDraftKind) -> bool:
        if item_id in self._deltas:
            return False
        if len(self._deltas) >= _MAX_DRAFT_BLOCKS:
            return False
        self._deltas[item_id] = (kind, 0)
        return True

    def _start_block(
        self,
        agent_id: int,
        turn: UUID,
        item_id: str,
        kind: TimelineDraftKind,
        enqueue: Callable[[str], None],
    ) -> None:
        if not self._register(item_id, kind):
            return
        self._deltas[item_id] = (kind, 1)
        signal = TimelineDraft(
            agent_id=agent_id,
            epoch=self._scope.epoch,
            context_id=str(self._scope.context_id),
            turn_id=str(turn),
            block_id=str(timeline_id(str(turn), item_id)),
            kind=kind,
            delta_seq="1",
            op="append",
            text="",
        )
        enqueue(signal.model_dump_json())

    def _emit_text(
        self,
        agent_id: int,
        turn: UUID,
        item_id: str,
        kind: TimelineDraftKind,
        content: str,
        enqueue: Callable[[str], None],
    ) -> None:
        entry = self._deltas.get(item_id)
        if entry is None:
            return
        recorded_kind, sequence = entry
        if recorded_kind != kind:
            return
        for start in range(0, len(content), 16384):
            sequence += 1
            signal = TimelineDraft(
                agent_id=agent_id,
                epoch=self._scope.epoch,
                context_id=str(self._scope.context_id),
                turn_id=str(turn),
                block_id=str(timeline_id(str(turn), item_id)),
                kind=kind,
                delta_seq=str(sequence),
                op="append",
                text=content[start : start + 16384],
            )
            enqueue(signal.model_dump_json())
        self._deltas[item_id] = (kind, sequence)


@dataclass(frozen=True)
class _ExternalTurn:
    bridge_id: str
    scope: TimelineScope
    event_id: UUID
    origin: str


class ExternalDrafts:
    def __init__(
        self,
        pool: AsyncConnectionSource,
        incarnation: RuntimeIncarnation,
        mode: UserDeliveryMode,
        enqueue: Callable[[str], None],
        hint: Callable[[int, int], Awaitable[None]] | None,
        *,
        mid_turn: MidTurnRecovery | None = None,
    ) -> None:
        self._pool = pool
        self._incarnation = incarnation
        self._mode = mode
        self._enqueue = enqueue
        self._hint = hint
        self._mid_turn = mid_turn
        self._turn: _ExternalTurn | None = None
        self._ended = False
        self._deltas: dict[tuple[UUID | None, TimelineDraftKind], int] = {}

    @property
    def active_recovery(self) -> Callable[[], AbstractAsyncContextManager[None]] | None:
        return self._mid_turn.active if self._mid_turn is not None else None

    async def observe(self, event: BridgeEvent, session_id: str | None) -> None:
        if self._mid_turn is not None:
            self._mid_turn.notify()
        lease = self._incarnation.write_lease
        if lease is None or session_id is None or lease.session_id != session_id:
            return
        if isinstance(event, TurnStarted):
            await self._open(lease, event, session_id)
        elif isinstance(event, TextDelta):
            self._append(lease, event, kind="reply")
        elif isinstance(event, HarnessReasoningDelta):
            self._append(lease, event, kind="reasoning")
        elif (
            isinstance(event, (TurnCompleted, TurnFaulted))
            and self._turn is not None
            and self._turn.bridge_id == event.turn_id
        ):
            self._ended = True

    async def _open(self, lease: RuntimeWriteLease, event: TurnStarted, session_id: str) -> None:
        if self._turn is not None and self._turn.bridge_id == event.turn_id:
            return
        agent = self._incarnation.agent_id
        try:
            async with async_write_transaction(self._pool) as conn:
                scope = await active_scope(conn, agent, self._mode)
                if scope is None or scope.epoch != lease.epoch or not scope.reference_ready:
                    return
                _ = await lock_runtime_writer(conn, self._incarnation)
                if await active_scope(conn, agent, self._mode) != scope:
                    return
                proved = await (
                    await conn.execute(
                        """
                        SELECT 1 FROM runtime_record_bindings b
                        JOIN runtime_source_watermarks w USING (binding_id)
                        WHERE b.agent_id=%s AND b.epoch=%s AND b.session_id=%s AND b.machine=%s
                          AND b.state='active' AND b.process_generation=%s
                          AND w.source_kind='record' AND w.seal_id IS NOT NULL
                        """,
                        (agent, lease.epoch, session_id, lease.machine, event.generation),
                    )
                ).fetchone()
                if proved is None:
                    return
                origin = external_timeline_origin(scope.epoch, lease.harness, session_id)
                turn_id = _proved_turn_id(lease.harness, event, origin)
                if turn_id is None:
                    return
                turn = _ExternalTurn(event.turn_id, scope, turn_id, origin)
                head = await self._stage(conn, turn, boundary="opened")
            self._turn = turn
            self._ended = False
            self._deltas.clear()
            await self._publish(head)
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.debug("External timeline turn open deferred: {}", type(exc).__name__)

    def _append(
        self,
        lease: RuntimeWriteLease,
        event: TextDelta | HarnessReasoningDelta,
        *,
        kind: TimelineDraftKind,
    ) -> None:
        turn = self._turn
        if turn is None or self._ended or turn.bridge_id != event.turn_id:
            return
        if event.block is None and lease.harness != "antigravity":
            return
        block = timeline_id(turn.origin, event.block) if event.block else None
        key = (block, kind)
        if key not in self._deltas and len(self._deltas) >= _MAX_DRAFT_BLOCKS:
            return
        sequence = self._deltas.get(key, 0)
        for start in range(0, len(event.text), 16384):
            sequence += 1
            draft = TimelineDraft(
                agent_id=self._incarnation.agent_id,
                epoch=turn.scope.epoch,
                context_id=str(turn.scope.context_id),
                turn_id=str(turn.event_id),
                block_id=str(block) if block is not None else None,
                kind=kind,
                delta_seq=str(sequence),
                op="append",
                text=event.text[start : start + 16384],
            )
            self._enqueue(draft.model_dump_json())
        self._deltas[key] = sequence

    async def finish(self) -> None:
        turn = self._turn
        if turn is None or not self._ended:
            return
        try:
            async with async_write_transaction(self._pool) as conn:
                _ = await lock_runtime_writer(conn, self._incarnation)
                if await active_scope(conn, self._incarnation.agent_id, self._mode) != turn.scope:
                    return
                head = await self._stage(conn, turn, boundary="ended")
            await self._publish(head)
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.debug("External timeline turn end deferred: {}", type(exc).__name__)

    async def _stage(
        self, conn: AsyncConnection, turn: _ExternalTurn, *, boundary: Literal["opened", "ended"]
    ) -> int | None:
        event = turn_event(
            self._incarnation.agent_id,
            turn.scope.epoch,
            turn.scope.context_id,
            turn.event_id,
            boundary=boundary,
        )
        return await append_batches(
            conn, self._incarnation, turn.scope.epoch, turn.scope.context_id, (event,), ()
        )

    async def _publish(self, head: int | None) -> None:
        if head is not None and self._hint is not None:
            await self._hint(self._incarnation.agent_id, head)


def _proved_turn_id(harness: str, event: TurnStarted, origin: str) -> UUID | None:
    if harness == "codex":
        return timeline_id(origin, event.provider_turn_id) if event.provider_turn_id else None
    if len(event.keys) != 1:
        return None
    return external_input_turn_id(origin, event.generation, event.keys[0])


def external_drafts_for_turn(
    incarnation: RuntimeIncarnation,
    enqueue: Callable[[str], None],
    recovery: HostRecordRecovery,
    harness: Harness,
) -> ExternalDrafts | None:
    if harness is Harness.MEIVA:
        return None
    return ExternalDrafts(
        recovery.pool,
        incarnation,
        recovery.delivery_mode,
        enqueue,
        recovery.publish_head,
        mid_turn=recovery.mid_turn(incarnation),
    )
