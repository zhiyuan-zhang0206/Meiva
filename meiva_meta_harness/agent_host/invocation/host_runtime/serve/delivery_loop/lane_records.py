"""What a delivery lane reads and writes in its Agent's `agent.db`, off the event loop."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.values import TimelineItem
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    require_host_runner,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.projected_turn import ProviderTurn
from meiva_meta_harness.agent_host.invocation.provider.records.call_order import call_of_output
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    read_delivery_interrupt,
    record_delivery_batch,
    record_delivery_interrupt,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    TurnStop,
    cancel_open_turn,
    close_open_turn,
    record_open_turn,
    stop_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.refusal_note import (
    record_session_refusal,
    record_unfinished_close,
)
from meiva_meta_harness.agent_host.invocation.settlement.settled_input import (
    is_settled,
    note_undecided_inputs,
    settle_uncertain_inputs,
    settle_without_record,
)
from meiva_meta_harness.agent_host.invocation.settlement.stop_note import settle_stop
from meiva_meta_harness.agent_host.invocation.settlement.timeline_display import (
    NotShown,
    has_final_row,
    show,
    show_notice,
    show_step,
)
from meiva_meta_harness.domain.inbox.host_write import InboundRequest
from meiva_meta_harness.domain.inbox.sqlite_store import (
    HostInboundFact,
    newest_inbox_id,
    read_inbound_facts,
)
from meiva_meta_harness.domain.timeline.mapping import (
    normalize_utc_iso,
    publication_item_write,
    timeline_item_write_from_item,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

_PAGE = 128


@dataclass(frozen=True, slots=True)
class NewInputs:
    """The inbox rows after a cursor: the newest id seen, and those that are not settled."""

    cursor: int
    open: tuple[HostInboundFact, ...]


@dataclass(frozen=True, slots=True)
class StoppedTurn:
    """The turn the user stops, the inputs it had taken, and its name in the open turn.

    While the Host ends the turn for its own cause, the stop decides only that the Agent does not
    resume it, and only as long as the Agent has not been told to."""

    selection: str
    inputs: tuple[int, ...]
    provider_turn_id: str
    closing: bool = False

    @property
    def member(self) -> int | None:
        return min(self.inputs, default=None)


def _stop_turn(conn: Connection, turn: StoppedTurn, at: str | None) -> bool:
    """Settle the inputs of `turn` for good; False when the stop comes too late."""
    cancelled = cancel_open_turn(conn, turn.provider_turn_id, turn.inputs)
    if turn.closing and not cancelled:
        return False
    settle_without_record(conn, turn.inputs, at)
    return True


# meiva:note
# SQLite creates the `-shm` file again whenever nobody else has a database open, and on a busy disk
# that one call has taken seconds. A lane therefore never opens a database on the event loop, where
# it would stop every request, stream and peer of the Host. Sharded single-thread executors keep
# every step of one Agent strictly ordered (so an older state of its turn never replaces a newer
# one) while distinct Agents commit in parallel under `AgentLocks`, without occupying the asyncio
# default thread pool that serves web requests and files.
_LANE_SHARDS = 8


@dataclass(frozen=True, slots=True)
class LaneRecords:
    writes: HostLocalWrites
    now: Callable[[], datetime]
    _shards: tuple[ThreadPoolExecutor, ...] = field(
        default_factory=lambda: tuple(
            ThreadPoolExecutor(1, f"lane-records-{idx}") for idx in range(_LANE_SHARDS)
        ),
        init=False,
    )
    # The open turn that a message stopped, by Agent, until the turn or its session is over. A step
    # asked before the lane heard of it still names the turn's inputs and must not bring them back.
    # Each shard dict is accessed exclusively by its own shard thread.
    _stopped_by_shard: tuple[dict[UUID, str], ...] = field(
        default_factory=lambda: tuple({} for _ in range(_LANE_SHARDS)),
        init=False,
    )

    def _shard(self, agent: UUID) -> int:
        return agent.int % _LANE_SHARDS

    def _stopped(self, agent: UUID) -> dict[UUID, str]:
        return self._stopped_by_shard[self._shard(agent)]

    async def _run[T](self, agent: UUID, step: Callable[[], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(
            self._shards[self._shard(agent)], step
        )

    async def _write[T](self, agent: UUID, step: Callable[[Connection], T]) -> T:
        """`step` in one write transaction."""

        def write() -> T:
            with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
                return step(conn)

        return await self._run(agent, write)

    async def _write_own[T](self, agent: UUID, step: Callable[[Connection], T]) -> T | None:
        """`step` in one write transaction, or None where a client runs the Agent."""

        def write() -> T | None:
            with self.writes.local_turn_transaction(agent, write=True) as (conn, hosted):
                return step(conn) if hosted.runner is Runner.HOST else None

        return await self._run(agent, write)

    async def new_inputs(self, agent: UUID, after: int) -> NewInputs:
        def read() -> NewInputs:
            cursor, found = after, list[HostInboundFact]()
            with self.writes.local_turn_transaction(agent, write=False) as (conn, hosted):
                if hosted.runner is not Runner.HOST:
                    return NewInputs(after, ())
                while rows := read_inbound_facts(conn, agent, after_id=cursor, limit=_PAGE):
                    cursor = rows[-1].receipt.inbox_id
                    found.extend(
                        fact for fact in rows if not is_settled(conn, fact.receipt.inbox_id)
                    )
            return NewInputs(cursor, tuple(found))

        return await self._run(agent, read)

    async def newest_input(self, agent: UUID) -> int:
        def read() -> int:
            with self.writes.local_turn_transaction(agent, write=False) as (conn, hosted):
                require_host_runner(hosted)
                return newest_inbox_id(conn)

        return await self._run(agent, read)

    async def offer(self, agent: UUID, batch: HarnessTurn) -> bool:
        """Record that a session is about to get `batch`; False when it must not."""
        ids = tuple(fact.receipt.inbox_id for fact in batch.members)
        at = self.now().isoformat()

        def record(conn: Connection) -> bool:
            record_delivery_batch(conn, batch.key, ids, agent=agent, created_at=at)
            return True

        return await self._write_own(agent, record) or False

    async def mark_delivered(
        self, agent: UUID, inbox_ids: Sequence[int]
    ) -> tuple[TimelineItemV4, ...]:
        ids, at = tuple(dict.fromkeys(inbox_ids)), normalize_utc_iso(self.now().isoformat())

        def mark(conn: Connection) -> tuple[TimelineItemV4, ...]:
            store = TimelineStoreV4()
            marked = (
                store.mark_inbox_completed(conn, inbox_id, ended_at=at, promote_to_tail=True)
                for inbox_id in ids
            )
            return tuple(item for item in marked if item is not None)

        return (await self._write_own(agent, mark) or ()) if ids else ()

    async def open_turn(self, agent: UUID, turn: OpenTurn) -> None:
        await self._write(agent, lambda conn: self._record_open(conn, agent, turn))

    def _record_open(self, conn: Connection, agent: UUID, turn: OpenTurn) -> None:
        stopped = self._stopped(agent).get(agent) == turn.provider_turn_id
        record_open_turn(conn, replace(turn, inbox_ids=()) if stopped else turn)

    async def cancel_turn(self, agent: UUID, turn: StoppedTurn) -> bool:
        at = normalize_utc_iso(self.now().isoformat())
        return await self._write(agent, lambda conn: _stop_turn(conn, turn, at)) or False

    async def end_turn(self, agent: UUID, turn: ProviderTurn) -> None:
        def end(conn: Connection) -> None:
            close_open_turn(conn, turn)
            stopped = self._stopped(agent)
            if stopped.get(agent) == turn.provider_turn_id:
                del stopped[agent]

        await self._write(agent, end)

    async def mark_stopped(self, agent: UUID, stop: TurnStop) -> None:
        await self._write(agent, lambda conn: stop_open_turn(conn, stop))

    async def settle_stop(
        self,
        agent: UUID,
        stop: TurnStop,
        *,
        uncertain: frozenset[int],
        undecided: frozenset[int] = frozenset(),
        held: frozenset[int] = frozenset(),
        lost: tuple[str, ...] = (),
    ) -> None:
        """Tell the Agent what a stop ended, settle the inputs whose outcome is uncertain, and name
        those that wait for a readable record."""
        at = self.now()

        def settle() -> None:
            with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
                told = settle_stop(
                    conn,
                    agent,
                    stop,
                    uncertain=uncertain,
                    undecided=undecided,
                    held=held,
                    lost=lost,
                )
                settle_uncertain_inputs(conn, agent, uncertain, at, told=told)
                note_undecided_inputs(conn, agent, undecided, at)
            # The session is over, and the next one may use the names of its turns again.
            _ = self._stopped(agent).pop(agent, None)

        await self._run(agent, settle)

    async def settle_uncertain(
        self, agent: UUID, uncertain: frozenset[int], *, undecided: frozenset[int]
    ) -> None:
        at = self.now()

        def settle(conn: Connection) -> None:
            settle_uncertain_inputs(conn, agent, uncertain, at)
            note_undecided_inputs(conn, agent, undecided, at)

        await self._write(agent, settle)

    async def note_refusal(self, agent: UUID, error: Exception) -> None:
        at = self.now()
        await self._write(agent, lambda conn: record_session_refusal(conn, error, at))

    async def note_unfinished_close(self, agent: UUID, error: Exception, began: str) -> bool:
        """Say that the session does not close; False while the timeline does not show it."""
        at = self.now()
        return await self._write(
            agent, lambda conn: record_unfinished_close(conn, error, began, at)
        )

    async def publish_inline(self, agent: UUID, key: str, message: str) -> None:
        at = self.now()

        def publish(conn: Connection) -> None:
            _ = show_notice(
                conn,
                publication_item_write(
                    item_id=f"pub:{key}", source_key=key, content=message, created_at=at
                ),
            )

        await self._write_own(agent, publish)

    async def close_steps(
        self, agent: UUID, running_turn: str | None
    ) -> tuple[TimelineItemV4, ...]:
        """Close the steps that a turn other than `running_turn` left open."""

        def close(conn: Connection) -> tuple[TimelineItemV4, ...]:
            return tuple(TimelineStoreV4().interrupt_streaming(conn, running_turn=running_turn))

        return await self._write_own(agent, close) or ()

    async def save_step(
        self,
        agent: UUID,
        item: TimelineItem,
        *,
        turn_id: str,
        provider_turn: ProviderTurn,
        harness: Harness,
        beside: Collection[str] = (),
    ) -> tuple[TimelineItemV4, ...]:
        """Save one step of a turn, and return the rows that changed, its own last. There is none
        when it is final or refused. `beside` are the other calls of the same model message."""
        status = (
            TimelineItemStatus.STREAMING if item.activity_pending else TimelineItemStatus.COMPLETED
        )

        row = timeline_item_write_from_item(
            item,
            item_id=item.item_id,
            turn_id=turn_id,
            parent_item_id=call_of_output(item.item_id),
            status=status,
            harness=harness,
            session_id=provider_turn.session_id,
            provider_turn_id=provider_turn.provider_turn_id,
        )
        return await self._write(agent, lambda conn: show_step(conn, row, beside=beside))

    async def open_reply(
        self,
        agent: UUID,
        item_id: str,
        *,
        turn_id: str,
        provider_turn: ProviderTurn,
        harness: Harness,
    ) -> TimelineItemV4 | None:
        """The empty row that a streamed reply grows in; None when the text cannot be watched.

        It opens with the first text for the user, and its `started_at` says when that was."""
        at = self.now().astimezone(UTC).isoformat()
        row = TimelineItemWrite(
            item_id=item_id,
            turn_id=turn_id,
            kind=TimelineItemKind.ASSISTANT_MESSAGE,
            status=TimelineItemStatus.STREAMING,
            show_timestamp=True,
            payload="",
            created_at=at,
            started_at=at,
            meta=TimelineItemMeta(
                harness=harness,
                session_id=provider_turn.session_id,
                provider_turn_id=provider_turn.provider_turn_id,
                reply_mode="naive",
            ),
        )

        def save(conn: Connection) -> TimelineItemV4 | None:
            if has_final_row(conn, item_id):
                return None
            # An empty row has nothing to keep. The text has its own row when it is complete.
            shown = show(conn, f"item {item_id}", lambda: TimelineStoreV4().upsert_item(conn, row))
            return None if isinstance(shown, NotShown) else shown

        return await self._write(agent, save)

    async def check_host_runner(self, agent: UUID) -> None:
        def check() -> None:
            with self.writes.local_turn_transaction(agent, write=False) as (_conn, hosted):
                require_host_runner(hosted)

        await self._run(agent, check)

    async def accept_interrupt(
        self,
        request: InboundRequest,
        running: Callable[[], StoppedTurn | None],
    ) -> tuple[str | None, int | None]:
        """Take a message that stops the turn `running` names, once. A crash from then on does not
        resume that turn.

        Returns the turn to stop and the input it had taken, also for a repeated request."""

        at = normalize_utc_iso(self.now().isoformat())
        agent = request.agent

        def accept() -> tuple[str | None, int | None]:
            with self.writes.local_turn_transaction(agent, write=True) as (conn, hosted):
                require_host_runner(hosted)
                accepted = self.writes.stage_inbound(conn, request, target=agent, hosted=hosted)
                inbox_id = accepted.receipt.inbox_id
                if not accepted.inserted:
                    _, stopped, member = read_delivery_interrupt(conn, inbox_id)
                    return stopped, member
                turn = running()
                if turn is None or not _stop_turn(conn, turn, at):
                    record_delivery_interrupt(conn, inbox_id, None, None)
                    return None, None
                record_delivery_interrupt(conn, inbox_id, turn.selection, turn.member)
            self._stopped(agent)[agent] = turn.provider_turn_id
            return turn.selection, turn.member

        return await self._run(agent, accept)
