import asyncio
import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection
from typing import TypedDict
from uuid import UUID

from langchain_core.messages import HumanMessage
from pydantic import TypeAdapter

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import read_receipt
from base.agents.messages.envelope import sender_class
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.to_user.steps.host_store import read_agent_steps
from base.api_contracts.agent_contract import Harness
from base.host.boundary.untyped import object_of
from base.lm.system_note import wrap_system_note
from meiva.input_composer.handoff import (
    RECENT_EXCHANGES,
    HandoffFacts,
    HumanExchange,
    handoff_notes,
)
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HARNESS_HANDOFF_KIND,
    HarnessTurn,
    HostLocalWrites,
    inbound_source,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    has_projection_schema,
)

from ...capabilities.user.contracts import (
    QuotaTransition,
    RuntimePin,
    StoredRuntimePin,
)
from ...config import AgentConfig
from ..questions import HostQuestions

_SCAN_ROWS = 32


class _HandoffPayload(TypedDict):
    notes: tuple[HumanMessage, ...]


_PAYLOAD = TypeAdapter(_HandoffPayload)


def _pending_inbox_count(conn: Connection, running: frozenset[int] = frozenset()) -> int:
    excluded: list[str] = []
    if has_projection_schema(conn):
        excluded.append(
            "NOT EXISTS ("
            "SELECT 1 FROM host_projected_turn_inputs AS inputs "
            "WHERE inputs.inbox_id = host_inbox.id"
            ")"
        )
    if running:
        excluded.append("host_inbox.id NOT IN (SELECT value FROM json_each(?))")
    where = " AND ".join(("kind IN ('chat', 'message')", *excluded))
    values: tuple[object, ...] = (json.dumps(sorted(running)),) if running else ()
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
    reader: ProjectionReader, agent: UUID, transition: QuotaTransition, letter: str | None
) -> HandoffFacts:
    running: frozenset[int] = (
        frozenset() if reader.running_inboxes is None else reader.running_inboxes(agent)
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


def _recent_entries(reader: ProjectionReader, agent: UUID) -> tuple[ProjectedTimelineEntry, ...]:
    rows = reader.read_candidates(
        agent,
        cursor=None,
        descending=True,
        limit=_SCAN_ROWS,
        authorize=None,
        replay_work=False,
        include_cli=False,
    )
    return tuple(row for row in rows if isinstance(row, ProjectedTimelineEntry))


async def _recent_exchanges(reader: ProjectionReader, agent: UUID) -> tuple[HumanExchange, ...]:
    rows = await asyncio.to_thread(_recent_entries, reader, agent)
    exchanges: list[HumanExchange] = []
    for row in rows:
        turn = row.turn
        if turn is None:
            continue
        if row.live is not None and row.live.status is HostTurnStatus.RUNNING:
            continue
        human = row.fact.content if sender_class(inbound_source(row.fact)) == "user" else None
        reply = None
        if row.publication_id is not None:
            with suppress(LookupError, ValueError, OSError, RuntimeError):
                resolved = await reader.resolve_turn(
                    agent,
                    row.fact.receipt.inbox_id,
                    authorize=None,
                    replay_work=False,
                    need_reply=True,
                    need_timestamp=False,
                )
                reply = resolved.reply
        if human is not None or reply is not None:
            exchanges.append(HumanExchange(row.fact.receipt.inbox_id, human, reply))
        if len(exchanges) == RECENT_EXCHANGES:
            break
    return tuple(reversed(exchanges))


async def prepare_handoff(
    reader: ProjectionReader, agent: UUID, transition: QuotaTransition, letter: str | None
) -> InboundRequest:
    facts = await asyncio.to_thread(_handoff_facts, reader, agent, transition, letter)
    exchanges = await _recent_exchanges(reader, agent)
    notes = handoff_notes(
        replace(facts, exchanges=exchanges), now=reader.now(), inputs=TimestampPolicy.off()
    )
    identity = f"{facts.before.value}:{facts.after.value}:{transition.decided_at.isoformat()}:{facts.reason}"
    return InboundRequest(
        agent,
        OriginPrincipal("system"),
        OperationKey(f"quota-switch:{sha256(identity.encode()).hexdigest()}"),
        HARNESS_HANDOFF_KIND,
        wrap_system_note(
            f"Harness switched from {facts.before.value} to {facts.after.value} because {facts.reason}."
        ),
        _PAYLOAD.dump_json({"notes": notes}).decode(),
    )


def compose_handoff(request: HarnessTurn | HostTurnInput) -> tuple[HumanMessage, ...]:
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
    if pin is None or pin.quota_transition is None:
        return pin
    transition = pin.quota_transition
    if request is not None:
        transition = transition.model_copy(
            update={"inbox_id": record_handoff(writes, request), "letter": None}
        )
    if transition.wake:
        with writes.local_turn_transaction(agent, write=False) as (conn, _):
            transition = transition.model_copy(update={"wake": _pending_inbox_count(conn) == 0})
    return pin.model_copy(update={"quota_transition": transition})


def user_pin(
    base: AgentConfig,
    override: RuntimePin | None,
    previous: StoredRuntimePin | None,
    current: Harness,
    target: Harness,
    now: Callable[[], datetime],
) -> StoredRuntimePin | None:
    transition = None if previous is None else previous.quota_transition
    if override is None and target == current and transition is None:
        return None
    fallback = None if override is None else override.quota_fallback
    if fallback is None and override is not None and previous is not None:
        fallback = previous.quota_fallback
    if target != current:
        transition = QuotaTransition(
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
        quota_fallback=fallback,
        quota_transition=transition,
    )
