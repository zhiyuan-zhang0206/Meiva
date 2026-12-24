import asyncio
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection
from typing import TypedDict
from uuid import UUID

from pydantic import TypeAdapter

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.handoff import RECENT_EXCHANGES, HandoffFacts, HumanExchange, handoff_notes
from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import DELIVERABLE_INBOX_KINDS, InboxKind
from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
)
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.host.boundary.untyped import object_of
from base.lm.system_note import wrap_system_note
from base.log import logger
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.settlement.settled_input import INPUT_IS_SETTLED
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.quiet_notice import opens_turn_sql
from meiva_meta_harness.domain.inbox.sqlite_store import read_receipt
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_payload_visibility
from meiva_meta_harness.domain.to_user.steps.host_store import read_agent_steps

from ...capabilities.user.contracts import (
    HarnessTransition,
    RuntimePin,
    StoredRuntimePin,
)
from ...config import AgentConfig
from ..questions import HostQuestions


class _HandoffPayload(TypedDict):
    notes: tuple[OpeningNote, ...]


_PAYLOAD = TypeAdapter(_HandoffPayload)


def _pending_inbox_count(
    conn: Connection, running: frozenset[int] = frozenset(), *, waking_only: bool = False
) -> int:
    # A quiet notice is an unread input the new harness is told of, but it opens no turn of its
    # own; `waking_only` leaves it out when asking whether the inbox itself opens the next one.
    excluded = [f"NOT {INPUT_IS_SETTLED}"]
    if running:
        excluded.append("host_inbox.id NOT IN (SELECT value FROM json_each(?))")
    if waking_only:
        excluded.append(opens_turn_sql())
    where = " AND ".join(("kind IN (SELECT value FROM json_each(?))", *excluded))
    values: tuple[object, ...] = (json.dumps(sorted(DELIVERABLE_INBOX_KINDS)),)
    if running:
        values += (json.dumps(sorted(running)),)
    match object_of(
        conn.execute(
            f"SELECT count(*) FROM host_inbox WHERE {where}",  # noqa: S608
            values,
        ).fetchone
    ):
        case (int() as count,):
            return count
        case _:
            raise ValueError("Invalid pending inbox count")


def _handoff_facts(
    reader: ProjectionReader, agent: UUID, transition: HarnessTransition, letter: str | None
) -> HandoffFacts:
    running: frozenset[int] = (
        frozenset() if reader.running_inputs is None else frozenset(reader.running_inputs(agent))
    )
    with reader.writes.local_turn_transaction(agent, write=False) as (conn, _):
        steps = read_agent_steps(conn)
        pending = _pending_inbox_count(conn, running)
    return HandoffFacts(
        transition.from_harness,
        transition.to_harness,
        transition.reason,
        steps,
        HostQuestions(reader.writes, reader.now).read(agent),
        (),
        pending,
        letter,
    )


@dataclass(frozen=True, slots=True)
class _ScannedRow:
    """A row of the conversation: a message to the Agent, or what the user saw of its answer."""

    seq: int
    inbox_id: int | None
    human: str | None
    reply: str | None


def _scanned_row(row: object) -> _ScannedRow:
    match row:
        case (
            int() as seq,
            str() as kind,
            (str() | None) as source,
            str() as payload,
            str() as body_state,
            (int() | None) as inbox_id,
            str() as meta_json,
        ):
            pass
        case _:
            raise ValueError("Malformed timeline row during handoff scan")
    if kind == TimelineItemKind.USER_MESSAGE.value:
        return _ScannedRow(seq, inbox_id, payload, None)
    if body_state == TimelineBodyState.UNAVAILABLE.value:
        return _ScannedRow(seq, inbox_id, None, None)
    meta = TimelineItemMeta.model_validate_json(meta_json)
    vis = evaluate_assistant_payload_visibility(
        payload,
        reply_mode=meta.reply_mode,
        non_human_wake=bool(meta.non_human_wake),
        explicit_visibility=bool(meta.explicit_visibility),
        source=source,
    )
    return _ScannedRow(seq, inbox_id, None, vis.display_text if vis.user_facing else None)


def _scan(conn: Connection) -> Iterator[object]:
    """The rows of the conversation with the user, newest first."""
    yield from conn.execute(
        """
        SELECT seq, kind, source, payload, body_state, inbox_id, meta_json
        FROM timeline_items
        WHERE ((kind = 'user_message' AND status != 'pending') OR kind = 'assistant_message')
          AND NOT EXISTS (
              SELECT 1 FROM host_projected_turns t
              WHERE t.turn_key = timeline_items.turn_id AND t.origin = 'harness'
          )
        ORDER BY seq DESC
        """
    )


def _recent_exchanges(
    reader: ProjectionReader, agent: UUID
) -> tuple[tuple[HumanExchange, ...], int]:
    """The last exchanges, oldest first, and how many of their rows cannot be read.

    The timeline only shows what happened, so a row that cannot be read does not stop the switch."""
    exchanges: list[HumanExchange] = []
    unreadable = 0
    reply: str | None = None
    with reader.writes.local_turn_transaction(agent, write=False) as (conn, _):
        for raw in _scan(conn):
            try:
                row = _scanned_row(raw)
            except ValueError:
                logger.opt(exception=True).error("The handoff of agent {} leaves out a row", agent)
                unreadable += 1
                continue
            if row.human is None:
                reply = row.reply if reply is None else reply
                continue
            number = row.seq if row.inbox_id is None else row.inbox_id
            exchanges.append(HumanExchange(number, row.human, reply))
            reply = None
            if len(exchanges) == RECENT_EXCHANGES:
                break
    return tuple(reversed(exchanges)), unreadable


async def prepare_handoff(
    reader: ProjectionReader, agent: UUID, transition: HarnessTransition, letter: str | None
) -> InboundRequest:
    facts = await asyncio.to_thread(_handoff_facts, reader, agent, transition, letter)
    exchanges, unreadable = await asyncio.to_thread(_recent_exchanges, reader, agent)
    notes = handoff_notes(
        replace(facts, exchanges=exchanges, unreadable=unreadable),
        now=reader.now(),
        inputs=TimestampPolicy.off(),
    )
    identity = f"{facts.before.value}:{facts.after.value}:{transition.decided_at.isoformat()}:{facts.reason}"
    return InboundRequest(
        agent,
        OriginPrincipal("system"),
        OperationKey(f"harness-switch:{sha256(identity.encode()).hexdigest()}"),
        InboxKind.HARNESS_HANDOFF,
        wrap_system_note(
            f"Harness switched from {facts.before.value} to {facts.after.value} because {facts.reason}."
        ),
        _PAYLOAD.dump_json({"notes": notes}).decode(),
    )


def compose_handoff(request: HarnessTurn) -> tuple[OpeningNote, ...]:
    fact = request.handoff
    if fact is None or fact.payload_json is None:
        return ()
    return _PAYLOAD.validate_json(fact.payload_json)["notes"]


def record_handoff(writes: HostLocalWrites, request: InboundRequest) -> int:
    with writes.local_turn_transaction(request.agent, write=True) as (conn, _):
        receipt = read_receipt(conn, request.agent, request.principal, request.operation_key)
        if receipt is None:
            receipt = writes.stage_inbound(conn, request, target=request.agent).receipt
    return receipt.inbox_id


def switch_handoff(
    writes: HostLocalWrites,
    agent: UUID,
    pin: StoredRuntimePin | None,
    request: InboundRequest | None,
) -> StoredRuntimePin | None:
    if pin is None or pin.transition is None:
        return pin
    transition = pin.transition
    if request is not None:
        transition = transition.model_copy(update={"inbox_id": record_handoff(writes, request)})
    if transition.wake:
        with writes.local_turn_transaction(agent, write=False) as (conn, _):
            transition = transition.model_copy(
                update={"wake": _pending_inbox_count(conn, waking_only=True) == 0}
            )
    return pin.model_copy(update={"transition": transition})


def user_pin(
    base: AgentConfig,
    override: RuntimePin | None,
    previous: StoredRuntimePin | None,
    current: Harness,
    target: Harness,
    now: Callable[[], datetime],
) -> StoredRuntimePin | None:
    transition = None if previous is None else previous.transition
    if override is None and target == current and transition is None:
        return None
    if target != current:
        transition = HarnessTransition(
            from_harness=current,
            to_harness=target,
            reason="the user requested a harness switch",
            decided_at=now(),
            wake=True,
        )
    return StoredRuntimePin(
        harness=target,
        model=base.model if override is None else override.model,
        reasoning_effort=base.reasoning_effort if override is None else override.reasoning_effort,
        transition=transition,
    )
