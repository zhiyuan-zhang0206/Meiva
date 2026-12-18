import asyncio
from contextlib import suppress
from dataclasses import replace
from uuid import UUID

from langchain_core.messages import HumanMessage

from base.agents.messages.envelope import sender_class
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.to_user.steps.host_store import read_agent_steps
from base.host.boundary.untyped import object_of
from meiva.input_composer.handoff import (
    RECENT_EXCHANGES,
    HandoffFacts,
    HumanExchange,
    handoff_notes,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    QUOTA_RETRY_KIND,
    HostTurnInput,
    inbound_source,
)

from ..operator_contracts import QuotaTransition
from ..questions import HostQuestions

_SCAN_ROWS = 32


def _handoff_facts(
    turns: HostTurnExecutor, agent: UUID, transition: QuotaTransition
) -> HandoffFacts:
    with turns.writes.local_turn_transaction(agent, write=False) as (conn, _):
        steps = read_agent_steps(conn)
        pending = object_of(
            conn.execute(
                """
                SELECT count(*) FROM host_inbox WHERE kind IN ('chat', 'message') AND id > (
                    SELECT COALESCE(MAX(inbox_id), 0) FROM host_turns
                    WHERE NOT EXISTS (SELECT 1 FROM host_inbox WHERE id = inbox_id AND kind = ?)
                )
                """,
                (QUOTA_RETRY_KIND,),
            ).fetchone
        )
    match pending:
        case (int() as count,):
            return HandoffFacts(
                transition.from_harness,
                transition.to_harness,
                transition.reason,
                steps,
                HostQuestions(turns.writes, turns.now).read(agent),
                (),
                count,
                transition.letter,
            )
        case _:
            raise ValueError("Invalid pending inbox count")


async def _recent_exchanges(
    turns: HostTurnExecutor, agent: UUID, *, before: int, active: int
) -> tuple[HumanExchange, ...]:
    rows = await asyncio.to_thread(
        turns.read_page, agent, limit=_SCAN_ROWS, before_id=before, descending=True
    )
    exchanges: list[HumanExchange] = []
    for row in rows:
        turn = row.turn
        if turn is None or turn.inbox_id == active:
            continue
        human = row.fact.content if sender_class(inbound_source(row.fact)) == "user" else None
        reply = None
        if turn.publication_id is not None:
            with suppress(LookupError, ValueError, OSError, RuntimeError):
                reply = await turns.read_reply(agent, turn.inbox_id)
        if human is not None or reply is not None:
            exchanges.append(HumanExchange(turn.inbox_id, human, reply))
        if len(exchanges) == RECENT_EXCHANGES:
            break
    return tuple(reversed(exchanges))


async def compose_handoff(
    turns: HostTurnExecutor, request: HostTurnInput, *, inputs: TimestampPolicy
) -> tuple[HumanMessage, ...]:
    handoff = request.handoff
    if handoff is None or handoff.payload_json is None:
        return ()
    transition = QuotaTransition.model_validate_json(handoff.payload_json)
    agent = handoff.receipt.agent
    facts = await asyncio.to_thread(_handoff_facts, turns, agent, transition)
    exchanges = await _recent_exchanges(
        turns, agent, before=handoff.receipt.inbox_id, active=request.inbound.receipt.inbox_id
    )
    return handoff_notes(replace(facts, exchanges=exchanges), now=turns.now(), inputs=inputs)
