import logging
from collections import Counter
from datetime import UTC, datetime
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.owner_write import OriginPrincipal
from base.agents.messages.quote import owner_chat_quote
from base.agents.upload_delivery.owner_attachments import inbound_attachments
from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX, browser_send_id
from services.agent_runner.agent_host.invocation.owner_turn import (
    OwnerTimelineEntry,
    OwnerTurnExecutor,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerScopeCheck,
    OwnerTurnRecord,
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
    work_steps = item.work_steps
    if authorize is None:
        work_steps = tuple(
            step for step in work_steps if step.kind != "agent_chat" or step.user_facing
        )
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
            work_steps=work_steps,
            ended_at=None if item.timing is None else item.timing[1],
            replay_scope=authorize if item.may_replay_work else None,
        )
    )
    details.update(await _timeline_times(turns, agent, item, authorize, user_chat=user_chat))
    details.update(_work_timing_fields(item))
    details.update(_input_metadata_fields(item, user_chat=user_chat))
    return {
        **details,
        "input": fact.content,
        "kind": fact.kind,
        "input_source": input_source,
        "input_origin": _input_origin(fact.receipt.principal),
    }


def _work_timing_fields(item: OwnerTimelineEntry) -> dict[str, str]:
    details: dict[str, str] = {}
    if item.timing is not None:
        started_at, ended_at = item.timing
        details["started_at"] = started_at
        if ended_at is not None:
            details["ended_at"] = ended_at
    return details


def _input_metadata_fields(item: OwnerTimelineEntry, *, user_chat: bool) -> dict[str, object]:
    fact = item.fact
    details: dict[str, object] = {}
    quote = owner_chat_quote(fact.payload_json)
    if quote is not None:
        details["quote"] = quote.model_dump(mode="json")
    attachments = inbound_attachments(fact.payload_json)
    if attachments:
        details["attachments"] = [file.model_dump(mode="json") for file in attachments]
    key = fact.receipt.operation_key.value
    if user_chat and key.startswith(NODE_SEND_OPERATION_PREFIX):
        send_id = browser_send_id(f"web-send:{key.removeprefix(NODE_SEND_OPERATION_PREFIX)}")
        if send_id is not None:
            details["browser_send_id"] = send_id
    return details


async def render_turn(
    turns: OwnerTurnExecutor,
    agent: UUID,
    turn: OwnerTurnRecord,
    *,
    work_steps: tuple[TimelineItem, ...] = (),
    ended_at: str | None = None,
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
            reply, replayed = restored
            work_steps = _merge_work(work_steps, replayed)
            return {
                **response,
                "reply": reply if turn.publication_id is not None else None,
                **_work_fields(work_steps, active=False, ended_at=ended_at),
            }
    response.update(
        _work_fields(work_steps, active=turn.status.value == "running", ended_at=ended_at)
    )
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


def _merge_work(
    live: tuple[TimelineItem, ...], replay: tuple[TimelineItem, ...]
) -> tuple[TimelineItem, ...]:
    if not live:
        return replay
    merged = {item.item_id: item for item in live}
    recorded_ids = {item.item_id for item in replay}
    unmatched = Counter(
        (item.kind, item.source, item.payload) for item in live if item.item_id not in recorded_ids
    )
    for item in replay:
        observed = merged.get(item.item_id)
        if observed is not None:
            if item.payload and (not observed.payload or observed.activity_pending):
                merged[item.item_id] = item.model_copy(
                    update={
                        "started_at": item.started_at or observed.started_at,
                        "ended_at": item.ended_at or observed.ended_at,
                    }
                )
            continue
        shape = (item.kind, item.source, item.payload)
        if unmatched[shape] > 0:
            unmatched[shape] -= 1
        else:
            merged[item.item_id] = item
    return tuple(merged.values())


def _work_fields(
    work_steps: tuple[TimelineItem, ...], *, active: bool, ended_at: str | None
) -> dict[str, object]:
    if not work_steps:
        return {}
    return {
        "work_items": [
            _wire_work_item(step, active=active, turn_end=_utc_iso(ended_at))
            for step in work_steps
            if active or step.kind != "code_output" or not step.activity_pending
        ]
    }


def _wire_work_item(step: TimelineItem, *, active: bool, turn_end: str | None) -> dict[str, object]:
    started_at, ended_at = _utc_iso(step.started_at), _utc_iso(step.ended_at)
    if (
        not active
        and started_at is not None
        and ended_at is None
        and turn_end is not None
        and datetime.fromisoformat(turn_end) >= datetime.fromisoformat(started_at)
    ):
        ended_at = turn_end
    return step.model_copy(
        update={
            "activity_pending": step.activity_pending if active else None,
            "created_at": _utc_iso(step.created_at),
            "started_at": started_at,
            "ended_at": ended_at,
        }
    ).model_dump(mode="json", exclude_none=True)


def _input_origin(principal: OriginPrincipal) -> str:
    if principal.value.startswith("agent:"):
        return principal.value
    if principal.value.startswith("machine-schedule:"):
        return "schedule"
    return "system"


async def _timeline_times(
    turns: OwnerTurnExecutor,
    agent: UUID,
    item: OwnerTimelineEntry,
    authorize: OwnerScopeCheck | None,
    *,
    user_chat: bool,
) -> dict[str, str]:
    received_at = item.received_at
    if user_chat and received_at is None and item.turn is not None:
        received_at = await turns.replay_input_timestamp(agent, item.turn, authorize=authorize)
    times = {
        "input_created_at": _utc_iso(received_at),
        "reply_created_at": _utc_iso(item.reply_created_at),
    }
    return {key: value for key, value in times.items() if value is not None}


def _utc_iso(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC).isoformat() if stamp.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None
