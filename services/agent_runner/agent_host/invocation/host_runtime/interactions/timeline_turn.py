import asyncio
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ValidationError

from base.agents.history.live_cursor import TimelineCursor
from base.agents.history.live_timeline import LiveCliTurn, LiveTimelineEntry, PageAssembly
from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import EXTERNAL_MCP_PRINCIPAL, OriginPrincipal
from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from base.agents.messages.quote import host_chat_quote
from base.agents.to_user.delivery.timeline_row import TimelineRow
from base.agents.upload_delivery.host_attachments import inbound_attachments
from base.api_contracts.agent_contract import Harness
from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX, browser_send_id
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    HostTimelineEntry as HostTimelineEntry,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    read_timeline_rows,
    timeline_entries,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostScopeCheck,
    HostTurnFailure,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
    SenderLookup,
    inbound_content,
)
from services.agent_runner.agent_host.invocation.settlement.cli_turns import (
    CliTurn,
    read_cli_turn,
)

from ..config import ManagedBirthFacts
from .operator_contracts import (
    JSONAnswer,
    OperatorReconcileTurn,
    OperatorTimelinePage,
    operator_json,
)

_log = logging.getLogger(__name__)
_LIVE_PAGE_ENTRY_BYTES = 512 << 10


class AgentNumberReader(Protocol):
    def number(self, agent: UUID) -> int | None: ...


def _fallback_external_sender(
    agent: UUID,
    label: str | None,
    alias: int | None,
    external_lookup: SenderLookup | None,
) -> tuple[str | None, int | None]:
    if external_lookup is None or (label and alias is not None):
        return label, alias
    ext_label, ext_alias = external_lookup(agent)
    return (label if label else ext_label, alias if alias is not None else ext_alias)


def timeline_sender_lookup(
    shown_label: Callable[[UUID], str | None],
    births: Mapping[UUID, ManagedBirthFacts],
    aliases: LegacyAgentAliases | None,
    numbers: AgentNumberReader | None,
    *,
    external_lookup: SenderLookup | None = None,
) -> SenderLookup:
    """`shown_label` is the label a local Agent shows now (`peer.agent_label.ShownLabels`)."""

    def lookup(agent: UUID) -> tuple[str | None, int | None]:
        birth = births.get(agent)
        label = shown_label(agent)
        alias = None if birth is None else birth.alias
        if alias is None and aliases is not None:
            alias = aliases.by_agent.get(agent)
        if alias is None and numbers is not None:
            alias = numbers.number(agent)
        return _fallback_external_sender(agent, label, alias, external_lookup)

    return lookup


def check_live_row(contract: type[BaseModel], row: Mapping[str, object]) -> None:
    """Log a served row that breaks its contract; the web client leaves such a row out."""
    try:
        _ = contract.model_validate_json(json.dumps(row))
    except ValidationError as error:
        fields = sorted({".".join(map(str, issue["loc"])) for issue in error.errors()})
        _log.error(
            "Live timeline row %s breaks %s: %s",
            row.get("timeline_key") or row.get("inbox_id"),
            contract.__name__,
            fields,
        )


@dataclass(frozen=True, slots=True)
class TimelineRequestPlan:
    live_cursor: str | None
    attached_cursor: bool
    managed_cursor: bool
    prior_window: bool
    needs_attached: bool


def plan_timeline_request(query: OperatorTimelinePage) -> TimelineRequestPlan:
    descending = query.order == "desc"
    wrong_direction = (
        "after" in query.model_fields_set if descending else "before" in query.model_fields_set
    )
    if wrong_direction:
        raise ValueError("timeline cursor must match its order")
    live_cursor = query.before if descending else query.after
    attached_cursor = live_cursor is not None and live_cursor.startswith("attached:")
    if attached_cursor and not descending:
        raise ValueError("attached Chat cursor requires descending order")
    managed_cursor = live_cursor is not None and live_cursor.startswith("seq1:")
    prior_window = query.before_prior_id is not None and query.before_prior_id != "latest"
    needs_attached = descending and (live_cursor is None or attached_cursor)
    return TimelineRequestPlan(
        live_cursor,
        attached_cursor,
        managed_cursor,
        prior_window,
        needs_attached,
    )


def read_timeline_candidates(
    turns: HostTurnExecutor,
    agent: UUID,
    *,
    cursor: int | None,
    descending: bool,
    limit: int,
    authorize: HostScopeCheck | None,
    replay_work: bool,
) -> tuple[HostTimelineEntry | CliTurn, ...]:
    """Read inbox and CLI-turn candidates for one page in stored sequence order."""
    if type(limit) is not int or not 0 < limit <= 64:
        raise ValueError("invalid timeline page size")
    with turns.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
        conn,
        _,
    ):
        rows = read_timeline_rows(
            conn,
            cursor=cursor,
            descending=descending,
            limit=limit + 1,
        )
        facts = _candidate_facts(conn, agent, rows)
        entries = timeline_entries(
            conn,
            facts,
            may_replay_work=replay_work and turns.resolve_work_steps is not None,
        )
        return _ordered_candidates(conn, rows, entries)


def _candidate_facts(
    conn: Connection, agent: UUID, rows: Sequence[TimelineRow]
) -> list[HostInboundFact]:
    facts: list[HostInboundFact] = []
    for row in rows:
        if row.kind != "inbox":
            continue
        if row.inbox_id is None:
            raise ValueError("Malformed timeline inbox candidate")
        fact = read_inbound_fact(conn, agent, row.inbox_id)
        if fact is None:
            raise ValueError("Timeline inbox candidate disappeared in its snapshot")
        facts.append(fact)
    return facts


def _ordered_candidates(
    conn: Connection,
    rows: Sequence[TimelineRow],
    entries: Sequence[HostTimelineEntry],
) -> tuple[HostTimelineEntry | CliTurn, ...]:
    by_inbox = {entry.fact.receipt.inbox_id: entry for entry in entries}
    candidates: list[HostTimelineEntry | CliTurn] = []
    for row in rows:
        if row.kind == "inbox":
            if row.inbox_id is None:
                raise ValueError("Malformed timeline inbox candidate")
            entry = by_inbox.get(row.inbox_id)
            if entry is not None:
                candidates.append(entry)
            continue
        if row.publication_id is None:
            raise ValueError("Malformed timeline CLI turn candidate")
        turn = read_cli_turn(conn, row.publication_id, timeline_seq=row.seq)
        if turn is not None:
            candidates.append(turn)
    return tuple(candidates)


async def render_cli_turn(turns: HostTurnExecutor, agent: UUID, turn: CliTurn) -> dict[str, object]:
    reply: str | None = None
    resolve = turns.resolve_reply
    try:
        reply = None if resolve is None else await resolve(agent, turn.result) or None
    except (LookupError, ValueError, OSError, RuntimeError) as error:
        _log.warning("CLI turn reply unavailable for agent %s: %s", agent, type(error).__name__)
    return {
        "timeline_key": f"cli:{turn.after_inbox_id}:{turn.publication_id}",
        "timeline_seq": str(turn.timeline_seq),
        "entry_kind": "cli_turn",
        "publication_id": turn.publication_id,
        "publication_id_decimal": str(turn.publication_id),
        "result": turn.result.model_dump(mode="json"),
        "reply": reply,
        "reply_created_at": turn.created_at,
        **({"reply_unavailable": True} if reply is None else {}),
    }


@dataclass(frozen=True, slots=True)
class RenderedTimeline:
    entries: list[dict[str, object]]
    next_cursor: str | None


async def render_timeline_entries(
    turns: HostTurnExecutor,
    agent: UUID,
    candidates: Sequence[HostTimelineEntry | CliTurn],
    operator: OriginPrincipal,
    authorize: HostScopeCheck | None,
    *,
    limit: int,
    bounded: bool,
    sender_lookup: SenderLookup | None = None,
) -> RenderedTimeline:
    """Render one sequence-ordered page; a bounded page stops past its byte budget."""
    page = PageAssembly[dict[str, object], int](_LIVE_PAGE_ENTRY_BYTES if bounded else None)
    cached_lookup = None if sender_lookup is None else cache(sender_lookup)
    accepted = 0
    for item in candidates:
        if accepted >= limit:
            break
        if isinstance(item, CliTurn):
            rendered = await render_cli_turn(turns, agent, item)
            check_live_row(LiveCliTurn, rendered)
        else:
            rendered = await render_timeline_entry(
                turns, agent, item, operator, authorize, sender_lookup=cached_lookup
            )
            check_live_row(LiveTimelineEntry, rendered)
        size = len(json.dumps(rendered).encode()) + 2 if bounded else 0
        if not page.append((rendered,), before=item.timeline_seq, size=size):
            break
        accepted += 1
        if page.full:
            break
    position = page.continuation(more=accepted < len(candidates))
    cursor = None if position is None else TimelineCursor(position).encode()
    return RenderedTimeline(page.entries, cursor)


async def render_timeline_entry(
    turns: HostTurnExecutor,
    agent: UUID,
    item: HostTimelineEntry,
    operator: OriginPrincipal,
    authorize: HostScopeCheck | None,
    *,
    sender_lookup: SenderLookup | None = None,
) -> dict[str, object]:
    turn, fact = item.turn, item.fact
    input_source = "operator" if fact.receipt.principal == operator else "other"
    user_chat = fact.kind == "chat" and input_source == "operator"
    replayed_input, legacy_span = await _timeline_replay_start(
        turns, agent, item, authorize, user_chat=user_chat
    )
    work_steps = item.work_steps
    if authorize is None:
        work_steps = tuple(
            step for step in work_steps if step.kind != "agent_chat" or step.user_facing
        )
    details: dict[str, object] = (
        {
            "inbox_id": fact.receipt.inbox_id,
            "inbox_id_decimal": str(fact.receipt.inbox_id),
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
            legacy_span=legacy_span,
        )
    )
    details.update(_timeline_times(item, replayed_input if user_chat else None))
    details.update(_work_timing_fields(item))
    details.update(input_metadata_fields(fact, user_chat=user_chat))
    origin = input_origin(fact.receipt.principal)
    details.update(await _input_sender_fields(origin, sender_lookup, fact.payload_json))
    return {
        "timeline_key": f"inbox:{fact.receipt.inbox_id}",
        "timeline_seq": str(item.timeline_seq),
        "delivery": fact.delivery.value,
        **details,
        **(
            {"publication_seq": str(item.publication_seq)}
            if item.publication_seq is not None
            else {}
        ),
        **(
            {"foreground_inbox_id": item.foreground_inbox_id}
            if item.foreground_inbox_id is not None
            else {}
        ),
        "input": inbound_content(fact),
        "kind": fact.kind,
        "input_source": input_source,
        "input_origin": origin,
    }


def _work_timing_fields(item: HostTimelineEntry) -> dict[str, str]:
    details: dict[str, str] = {}
    if item.timing is not None:
        started_at, ended_at = item.timing
        details["started_at"] = started_at
        if ended_at is not None:
            details["ended_at"] = ended_at
    return details


def input_metadata_fields(fact: HostInboundFact, *, user_chat: bool) -> dict[str, object]:
    details: dict[str, object] = {}
    quote = host_chat_quote(fact.payload_json)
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
    turns: HostTurnExecutor,
    agent: UUID,
    turn: HostTurnRecord,
    *,
    work_steps: tuple[TimelineItem, ...] = (),
    ended_at: str | None = None,
    replay_scope: HostScopeCheck | None = None,
    legacy_span: tuple[str | None, str | None] | None = None,
) -> dict[str, object]:
    response: dict[str, object] = {
        "inbox_id": turn.inbox_id,
        "inbox_id_decimal": str(turn.inbox_id),
        "cancel_requested": turn.cancel_requested,
        "status": turn.status.value,
        "result": None if turn.result is None else turn.result.model_dump(mode="json"),
        "publication_id": turn.publication_id,
        "publication_id_decimal": None if turn.publication_id is None else str(turn.publication_id),
        "failure_reason": turn.failure_reason,
        "failure_detail": turn.failure_detail,
    }
    reply = None
    unavailable = False
    restored = (
        await turns.replay_timeline_work(agent, turn, authorize=replay_scope)
        if replay_scope is not None
        else None
    )
    if restored is not None:
        replayed_reply, replayed = restored
        work_steps = _merge_work(work_steps, replayed)
        if turn.publication_id is not None:
            reply = replayed_reply
    else:
        reply, unavailable = await _timeline_reply(turns, agent, turn, replay_scope)
    if turn.status is HostTurnStatus.COMPLETED and reply is not None:
        work_steps = tuple(
            step for step in work_steps if step.kind != "agent_chat" or not step.user_facing
        )
    response.update(
        _work_fields(
            work_steps,
            active=turn.status is HostTurnStatus.RUNNING,
            ended_at=ended_at,
            legacy_span=legacy_span,
        )
    )
    return {**response, "reply": reply, **({"reply_unavailable": True} if unavailable else {})}


async def _timeline_reply(
    turns: HostTurnExecutor, agent: UUID, turn: HostTurnRecord, authorize: HostScopeCheck | None
) -> tuple[str | None, bool]:
    if turn.result is None or turn.result.reply_ref is None:
        return None, False
    try:
        return await turns.read_reply(agent, turn.inbox_id, authorize=authorize), False
    except (LookupError, ValueError, OSError, RuntimeError) as error:
        _log.warning(
            "Host reply evidence unavailable for agent %s: %s", agent, type(error).__name__
        )
        return None, True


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
            merged[item.item_id] = _merge_recorded_step(observed, item)
            continue
        shape = (item.kind, item.source, item.payload)
        if unmatched[shape] > 0:
            unmatched[shape] -= 1
        else:
            merged[item.item_id] = item
    return tuple(merged.values())


def _merge_recorded_step(observed: TimelineItem, item: TimelineItem) -> TimelineItem:
    chosen = (
        item if item.payload and (not observed.payload or observed.activity_pending) else observed
    )
    return chosen.model_copy(
        update={
            "created_at": chosen.created_at or item.created_at,
            "started_at": chosen.started_at or item.started_at or observed.started_at,
            "ended_at": chosen.ended_at or item.ended_at or observed.ended_at,
        }
    )


def _work_fields(
    work_steps: tuple[TimelineItem, ...],
    *,
    active: bool,
    ended_at: str | None,
    legacy_span: tuple[str | None, str | None] | None,
) -> dict[str, object]:
    rendered = tuple(
        step
        for step in work_steps
        if active or step.kind != "code_output" or not step.activity_pending
    )
    timing = _derived_work_timing(rendered, legacy_span) if legacy_span is not None else {}
    details: dict[str, object] = {**timing}
    if work_steps:
        turn_end = _utc_iso(ended_at)
        details["work_items"] = [
            _wire_work_item(step, active=active, turn_end=turn_end) for step in rendered
        ]
    return details


def _derived_work_timing(
    steps: tuple[TimelineItem, ...], span: tuple[str | None, str | None]
) -> dict[str, str]:
    native_start, reply_at = span
    started_at = _utc_time(native_start)
    if started_at is None:
        started_at = min(
            (stamp for step in steps if (stamp := _utc_time(step.started_at or step.created_at))),
            default=None,
        )
    ends = [_utc_time(reply_at)]
    ends.extend(_utc_time(step.ended_at or step.started_at or step.created_at) for step in steps)
    ended_at = max((stamp for stamp in ends if stamp is not None), default=None)
    if started_at is None or ended_at is None or ended_at < started_at:
        return {}
    return {"started_at": started_at.isoformat(), "ended_at": ended_at.isoformat()}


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


def input_origin(principal: OriginPrincipal) -> str:
    if principal.value.startswith("agent:"):
        return principal.value
    if principal == EXTERNAL_MCP_PRINCIPAL:
        return "external_agent:mcp"
    if principal.value.startswith("external:"):
        return f"agent:{principal.value.removeprefix('external:')}"
    if principal.is_host_schedule():
        return "schedule"
    return "system"


def _external_sender_from_payload(payload_json: str | None) -> tuple[str | None, int | None]:
    if not payload_json:
        return None, None
    try:
        parsed = object_of(json.loads, payload_json)
    except ValueError:
        return None, None
    if not is_object_dict(parsed):
        return None, None
    sender = parsed.get("external_sender")
    if not is_object_dict(sender):
        return None, None
    raw_label = sender.get("label")
    raw_alias = sender.get("alias")
    label = raw_label if isinstance(raw_label, str) and raw_label.strip() else None
    alias = raw_alias if isinstance(raw_alias, int) and not isinstance(raw_alias, bool) else None
    return label, alias


async def _lookup_sender_by_origin(
    origin: str, lookup: SenderLookup | None
) -> tuple[str | None, int | None]:
    if lookup is None or not origin.startswith("agent:"):
        return None, None
    try:
        sender = UUID(origin.removeprefix("agent:"))
    except ValueError:
        return None, None
    try:
        return await asyncio.to_thread(lookup, sender)
    except (OSError, SQLiteError) as error:
        _log.warning("Host timeline sender metadata unavailable: %s", type(error).__name__)
        return None, None


async def _input_sender_fields(
    origin: str, lookup: SenderLookup | None, payload_json: str | None = None
) -> dict[str, str]:
    label, alias = _external_sender_from_payload(payload_json)
    if not label or alias is None:
        found_label, found_alias = await _lookup_sender_by_origin(origin, lookup)
        label = label or found_label
        if alias is None:
            alias = found_alias
    return {
        **({"input_sender_label": label.strip()} if label and label.strip() else {}),
        **({"input_sender_alias": str(alias)} if alias is not None else {}),
    }


async def _timeline_replay_start(
    turns: HostTurnExecutor,
    agent: UUID,
    item: HostTimelineEntry,
    authorize: HostScopeCheck | None,
    *,
    user_chat: bool,
) -> tuple[str | None, tuple[str | None, str | None] | None]:
    turn = item.turn
    if turn is None:
        return None, None
    derive = item.timing is None and turn.status.value != "running"
    replayed_input = None
    if derive or (user_chat and item.received_at is None):
        replayed_input = await turns.replay_input_timestamp(agent, turn, authorize=authorize)
    return replayed_input, (replayed_input, item.reply_created_at) if derive else None


def _timeline_times(item: HostTimelineEntry, replayed_input: str | None) -> dict[str, str]:
    times = {
        "input_created_at": _utc_iso(item.received_at or replayed_input),
        "reply_created_at": _utc_iso(item.reply_created_at),
    }
    return {key: value for key, value in times.items() if value is not None}


def _utc_iso(value: str | None) -> str | None:
    stamp = _utc_time(value)
    return stamp.isoformat() if stamp is not None else None


def _utc_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


async def reconcile_operator_turn(
    turns: HostTurnExecutor,
    harness: Harness,
    agent: UUID,
    operator: str,
    query: OperatorReconcileTurn,
    *,
    prove: Callable[[UUID, str, str | None, str], HostTurnResult] | None,
    interrupt: Callable[..., Awaitable[tuple[HostTurnRecord, str]]] | None,
) -> JSONAnswer:
    if await asyncio.to_thread(turns.writes.client_binding, agent) is not None:
        return operator_json(409, {"error": "the current session is owned by the attached client"})
    if harness is Harness.ANTIGRAVITY:
        return await _reconcile_agy(turns, agent, operator, query, interrupt)
    if prove is None or harness not in (Harness.CODEX, Harness.CLAUDE_CODE):
        return operator_json(409, {"error": "no recovery verifier for this harness"})
    if query.session_id is None:
        return operator_json(400, {"error": "session_id is required for this harness"})
    return await asyncio.to_thread(
        _reconcile_external, turns, harness, agent, query, query.session_id, prove
    )


async def _reconcile_agy(
    turns: HostTurnExecutor,
    agent: UUID,
    operator: str,
    query: OperatorReconcileTurn,
    interrupt: Callable[..., Awaitable[tuple[HostTurnRecord, str]]] | None,
) -> JSONAnswer:
    if interrupt is None:
        return operator_json(409, {"error": "no recovery verifier for this harness"})
    try:
        settled, resolved_session = await interrupt(
            agent,
            int(query.inbox_id),
            operator=operator,
            decided_at=turns.now(),
            session_id=query.session_id,
            dry_run=query.dry_run,
        )
    except HostTurnNotFoundError:
        raise
    except LookupError:
        return operator_json(409, {"error": "turn is not awaiting reconciliation"})
    except ValueError as error:
        _log.warning("Antigravity turn interruption refused: %s", type(error).__name__)
        return operator_json(409, {"error": "Antigravity turn could not be interrupted"})
    if not query.dry_run:
        turns.record_external_settlement(agent, settled)
    return operator_json(
        200,
        {
            "inbox_id": str(settled.inbox_id),
            "status": settled.status.value,
            "proven_outcome": HostTurnStatus.FAILED.value,
            "failure_reason": HostTurnFailure.INTERRUPTED.value,
            "session_id": resolved_session,
            "provider_turn_id": None,
            "would_publish_reply": False,
            "dry_run": query.dry_run,
        },
    )


def _reconcile_external(
    turns: HostTurnExecutor,
    harness: Harness,
    agent: UUID,
    query: OperatorReconcileTurn,
    session_id: str,
    prove: Callable[[UUID, str, str | None, str], HostTurnResult],
) -> JSONAnswer:
    turn = turns.read(agent, query.inbox_id)
    if turn is None:
        raise HostTurnNotFoundError("turn has not been claimed")
    if turn.status is not HostTurnStatus.RECONCILIATION_REQUIRED:
        return operator_json(409, {"error": "turn is not awaiting reconciliation"})
    try:
        result = prove(agent, session_id, query.provider_turn_id, turn.inbox_operation_id)
    except (OSError, RuntimeError) as error:
        _log.warning(
            "Native record reconciliation could not prove the turn: %s", type(error).__name__
        )
        return operator_json(409, {"error": "provider record could not prove completion"})
    if result.harness != harness.value:
        return operator_json(409, {"error": "provider record belongs to another harness"})
    if not query.dry_run:
        try:
            turn = turns.reconcile(agent, query.inbox_id, proven_outcome=result)
        except LookupError:
            return operator_json(409, {"error": "turn changed during reconciliation"})
    return operator_json(
        200,
        {
            "inbox_id": str(turn.inbox_id),
            "status": turn.status.value,
            "proven_outcome": HostTurnStatus.COMPLETED.value,
            "session_id": result.session_id,
            "provider_turn_id": result.provider_turn_id,
            "would_publish_reply": result.reply_ref is not None,
            "dry_run": query.dry_run,
        },
    )
