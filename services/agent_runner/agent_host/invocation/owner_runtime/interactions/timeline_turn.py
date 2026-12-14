import logging
from uuid import UUID

from base.agents.inbox.owner_write import OriginPrincipal
from base.agents.messages.quote import owner_chat_quote
from base.agents.upload_delivery.owner_attachments import inbound_attachments
from services.agent_runner.agent_host.invocation.owner_turn import (
    OwnerTimelineEntry,
    OwnerTurnExecutor,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerScopeCheck,
    OwnerTurnRecord,
    OwnerWorkStep,
)

_log = logging.getLogger(__name__)


async def render_timeline_entry(
    turns: OwnerTurnExecutor,
    agent: UUID,
    item: OwnerTimelineEntry,
    operator: OriginPrincipal,
    authorize: OwnerScopeCheck | None,
) -> dict[str, object]:
    turn, fact = item.turn, item.fact
    input_source = "operator" if fact.receipt.principal == operator else "other"
    user_chat = fact.kind == "chat" and input_source == "operator"
    details: dict[str, object] = (
        {
            "inbox_id": fact.receipt.inbox_id,
            "generation": fact.receipt.generation,
            "status": "received",
            "result": None,
            "publication_id": None,
            "failure_reason": None,
            "reply": None,
        }
        if turn is None
        else await render_turn(
            turns,
            agent,
            turn,
            work_steps=item.work_steps if user_chat else (),
            replay_scope=authorize if user_chat and item.may_replay_work else None,
        )
    )
    quote = owner_chat_quote(fact.payload_json)
    attachments = inbound_attachments(fact.payload_json)
    if attachments:
        details["attachments"] = [file.model_dump(mode="json") for file in attachments]
    return {
        **details,
        "input": fact.content,
        "kind": fact.kind,
        "input_source": input_source,
        **({"quote": quote.model_dump(mode="json")} if quote is not None else {}),
    }


async def render_turn(
    turns: OwnerTurnExecutor,
    agent: UUID,
    turn: OwnerTurnRecord,
    *,
    work_steps: tuple[OwnerWorkStep, ...] = (),
    replay_scope: OwnerScopeCheck | None = None,
) -> dict[str, object]:
    response: dict[str, object] = {
        "inbox_id": turn.inbox_id,
        "inbox_id_decimal": str(turn.inbox_id),
        "cancel_requested": turn.cancel_requested,
        "generation": turn.generation,
        "status": turn.status.value,
        "result": None if turn.result is None else turn.result.model_dump(mode="json"),
        "publication_id": turn.publication_id,
        "publication_id_decimal": None if turn.publication_id is None else str(turn.publication_id),
        "failure_reason": turn.failure_reason,
    }
    if replay_scope is not None:
        restored = await turns.replay_timeline_work(agent, turn, authorize=replay_scope)
        if restored is not None:
            reply, work_steps = restored
            return {**response, "reply": reply, **_work_fields(work_steps)}
    response.update(_work_fields(work_steps))
    if turn.result is None or turn.result.reply_ref is None:
        return {**response, "reply": None}
    try:
        reply = await turns.read_reply(agent, turn.inbox_id)
    except (LookupError, ValueError, OSError, RuntimeError) as error:
        _log.warning(
            "Owner reply evidence unavailable for agent %s: %s", agent, type(error).__name__
        )
        return {**response, "reply": None, "reply_unavailable": True}
    return {**response, "reply": reply}


def _work_fields(work_steps: tuple[OwnerWorkStep, ...]) -> dict[str, object]:
    if not work_steps:
        return {}
    return {"work_steps": [step.model_dump(mode="json") for step in work_steps]}
