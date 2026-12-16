from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from pydantic import TypeAdapter

from base.agents.inbox.host_write import OperationKey
from base.agents.messages.quote import quoted_context
from base.api_contracts.live_chat import (
    MAX_WATCH_EVENTS,
    LiveChatEvent,
    LiveWatchPage,
    TimelineHead,
    is_chat_view_action,
)
from base.api_contracts.user_delivery import AgentStepsSnapshot
from base.cluster.authority.peer_contract.trust import canonical_json
from base.daemon.health import RouteHandler
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_sequence
from services.agent_runner.external_mcp import EventHub, SubscriptionTarget

from ..host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    ExternalInboxItem,
    ExternalReplyItem,
    ExternalScheduleStore,
    ExternalWorkStepItem,
    WorkStepInput,
)
from ..host_db.external_work_steps import utc_iso_or_none
from ..peer.chat_view import ChatViewSubmission
from ..peer.operator_wire import ScopedOperatorCall
from .operator_contracts import (
    OperatorAnswerQuestions,
    OperatorScopedWatch,
    OperatorSubmit,
    OperatorTimelinePage,
    operator_json,
)
from .quote_admission import check_external_send_quote, parse_external_quote

_WATCH_SECONDS = 3.0
_RETAINED_EVENTS = 2 * MAX_WATCH_EVENTS
_RAW_JSON = TypeAdapter(object)

type JSONAnswer = tuple[int, bytes, str]


def format_utc(now: datetime) -> str:
    return now.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_work_step_inputs(steps: Sequence[Mapping[str, object]]) -> list[WorkStepInput]:
    out: list[WorkStepInput] = []
    for raw in steps:
        pending = raw.get("activity_pending")
        out.append(
            WorkStepInput(
                item_id=str(raw["item_id"]),
                kind=str(raw["kind"]),
                payload=str(raw["payload"]),
                source=str(raw["source"]) if isinstance(raw.get("source"), str) else None,
                created_at=(
                    str(raw["created_at"]) if isinstance(raw.get("created_at"), str) else None
                ),
                started_at=(
                    str(raw["started_at"]) if isinstance(raw.get("started_at"), str) else None
                ),
                ended_at=str(raw["ended_at"]) if isinstance(raw.get("ended_at"), str) else None,
                activity_pending=pending if isinstance(pending, bool) else None,
            )
        )
    return out


@dataclass(slots=True)
class _Mailbox:
    revision: int = 0
    events: deque[tuple[int, LiveChatEvent]] = field(
        default_factory=lambda: deque(maxlen=_RETAINED_EVENTS)
    )
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    waiters: int = 0

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()


class ExternalWatch:
    def __init__(self, incarnation: str) -> None:
        self._agents: dict[UUID, _Mailbox] = {}
        self._incarnation = incarnation[:32]

    def publish(self, agent: UUID) -> None:
        box = self._agents.setdefault(agent, _Mailbox())
        box.revision += 1
        box.events.append((box.revision, TimelineHead()))
        box.notify()

    async def wait(self, agent: UUID, generation: int, cursor: str | None) -> LiveWatchPage:
        if generation != 0:
            raise ValueError("external agent generation is fixed at 0")
        box = self._agents.setdefault(agent, _Mailbox())
        prefix, _, raw_revision = (cursor or "").partition(":")
        if prefix != self._incarnation:
            return LiveWatchPage(cursor=f"{self._incarnation}:{box.revision}", reset=True)
        revision = int(raw_revision)
        if box.waiters >= 64:
            raise ConnectionError("Live Chat watch is busy")
        if box.revision == revision:
            box.waiters += 1
            try:
                async with asyncio.timeout(_WATCH_SECONDS):
                    _ = await box.changed.wait()
            except TimeoutError:
                return self._page(box, revision)
            finally:
                box.waiters -= 1
        return self._page(box, revision)

    def _page(self, box: _Mailbox, revision: int) -> LiveWatchPage:
        floor = box.events[0][0] - 1 if box.events else box.revision
        if not floor <= revision <= box.revision:
            return LiveWatchPage(cursor=f"{self._incarnation}:{box.revision}", reset=True)
        page = [(seq, event) for seq, event in box.events if seq > revision][:MAX_WATCH_EVENTS]
        last = page[-1][0] if page else revision
        return LiveWatchPage(
            cursor=f"{self._incarnation}:{last}",
            events=tuple(event for _, event in page),
        )


def external_roster_rows(
    store: ExternalAgentStore, conn: Connection, *, live: bool
) -> list[dict[str, object]]:
    schedules_by_agent: dict[str, list[dict[str, object]]] = {}
    for sched in ExternalScheduleStore().list_schedules(conn):
        if sched.enabled and sched.status != "cancelled":
            schedules_by_agent.setdefault(sched.target_agent_uuid, []).append(sched.to_live_wire())
    rows: list[dict[str, object]] = []
    for ext in store.list_agents(conn):
        trimmed_label = ext.label.strip()[:256]
        status = ext.status if ext.status in {"online", "running", "idling"} else "online"
        chat_view = store.read_chat_view(conn, ext.uuid)
        ext_schedules = schedules_by_agent.get(ext.uuid, [])
        rows.append(
            {
                "agent": ext.uuid,
                "generation": 0,
                "harness": ext.harness,
                "node": ext.connected_host,
                "alias": str(ext.alias) if live else ext.alias,
                "kind": "external",
                "status": status,
                "client_name": ext.client_name,
                "last_seen_at": ext.last_seen_at,
                "chat_view": chat_view.model_dump(mode="json"),
                "label": trimmed_label if trimmed_label else None,
                "active_schedules": ext_schedules,
                "active_schedules_count": len(ext_schedules),
                "capabilities": {
                    "submit": True,
                    "stop": False,
                    "answer_questions": True,
                    "set_chat_visibility": True,
                    "advance_chat_seen": True,
                    "mark_chat_unread": True,
                    "clear_chat_unread": True,
                },
            }
        )
    return rows


@dataclass(frozen=True, slots=True)
class _UnlinkedWorkTurn:
    turn_key: str
    steps: tuple[ExternalWorkStepItem, ...]
    anchor_time: str


def _dedupe_work_steps(steps: Sequence[ExternalWorkStepItem]) -> list[ExternalWorkStepItem]:
    by_id: dict[str, ExternalWorkStepItem] = {}
    for step in steps:
        by_id[step.item_id] = step
    return list(by_id.values())


def _parse_prefixed_int(turn_key: str, prefix: str) -> int | None:
    if not turn_key.startswith(prefix):
        return None
    suffix = turn_key.removeprefix(prefix)
    return int(suffix) if suffix.isdigit() and int(suffix) >= 1 else None


def _resolve_inbox_target(
    steps: Sequence[ExternalWorkStepItem],
    turn_key: str,
    inbox_by_op: Mapping[str, int],
    known_inbox_ids: set[int],
) -> int | None:
    for step in steps:
        if step.inbox_id is not None and step.inbox_id in known_inbox_ids:
            return step.inbox_id
    prefixed = _parse_prefixed_int(turn_key, "inbox:")
    if prefixed is not None and prefixed in known_inbox_ids:
        return prefixed
    return inbox_by_op.get(turn_key)


def _resolve_reply_target(
    steps: Sequence[ExternalWorkStepItem],
    turn_key: str,
    reply_by_key: Mapping[str, int],
    known_reply_ids: set[int],
) -> int | None:
    for step in steps:
        if step.display_id is not None and step.display_id in known_reply_ids:
            return step.display_id
    prefixed = _parse_prefixed_int(turn_key, "display:")
    if prefixed is not None and prefixed in known_reply_ids:
        return prefixed
    return reply_by_key.get(turn_key)


def _group_work_steps_for_timeline(
    work_rows: Sequence[ExternalWorkStepItem],
    inbox_items: Sequence[ExternalInboxItem],
    reply_items: Sequence[ExternalReplyItem],
) -> tuple[
    dict[int, list[ExternalWorkStepItem]],
    dict[int, list[ExternalWorkStepItem]],
    list[_UnlinkedWorkTurn],
]:
    by_turn: dict[str, list[ExternalWorkStepItem]] = {}
    for row in work_rows:
        by_turn.setdefault(row.turn_key, []).append(row)
    known_inbox = {item.id for item in inbox_items}
    inbox_by_op = {item.operation_key: item.id for item in inbox_items}
    known_reply = {rep.id for rep in reply_items}
    reply_by_key = {rep.reply_key: rep.id for rep in reply_items}
    by_inbox: dict[int, list[ExternalWorkStepItem]] = {}
    by_reply: dict[int, list[ExternalWorkStepItem]] = {}
    unlinked: list[_UnlinkedWorkTurn] = []
    for turn_key, group in by_turn.items():
        target_inbox = _resolve_inbox_target(group, turn_key, inbox_by_op, known_inbox)
        if target_inbox is not None:
            by_inbox.setdefault(target_inbox, []).extend(group)
            continue
        target_reply = _resolve_reply_target(group, turn_key, reply_by_key, known_reply)
        if target_reply is not None:
            by_reply.setdefault(target_reply, []).extend(group)
            continue
        deduped = tuple(_dedupe_work_steps(group))
        anchor = (
            utc_iso_or_none(deduped[0].started_at or deduped[0].created_at or deduped[0].updated_at)
            or deduped[0].updated_at
        )
        unlinked.append(_UnlinkedWorkTurn(turn_key=turn_key, steps=deduped, anchor_time=anchor))
    return (
        {k: _dedupe_work_steps(v) for k, v in by_inbox.items()},
        {k: _dedupe_work_steps(v) for k, v in by_reply.items()},
        unlinked,
    )


def _work_span_fields(steps: Sequence[ExternalWorkStepItem], *, active: bool) -> dict[str, object]:
    starts = [
        iso
        for s in steps
        if (iso := utc_iso_or_none(s.started_at or s.created_at or s.updated_at)) is not None
    ]
    fields: dict[str, object] = {"work_items": [s.to_wire_work_item(active=active) for s in steps]}
    if starts:
        fields["started_at"] = min(starts)
    if not active:
        ends = [
            iso
            for s in steps
            if (iso := utc_iso_or_none(s.ended_at or s.started_at or s.created_at or s.updated_at))
            is not None
        ]
        if ends:
            fields["ended_at"] = max(ends)
    return fields


def _build_inbox_timeline_entry(
    record: ExternalInboxItem,
    seq_id: int,
    attached: Sequence[ExternalWorkStepItem],
    reply_inbox_ids: set[int],
) -> dict[str, object]:
    is_operator = record.from_principal in {
        "user",
        "operator",
    } or record.from_principal.startswith("operator:")
    is_running = (
        bool(attached)
        and any(s.activity_pending is True for s in attached)
        and record.id not in reply_inbox_ids
    )
    status = (
        "running"
        if is_running
        else ("completed" if (record.acked_at is not None or attached) else "received")
    )
    entry: dict[str, object] = {
        "inbox_id": seq_id,
        "inbox_id_decimal": str(seq_id),
        "generation": 0,
        "status": status,
        "input": record.content,
        "input_created_at": record.created_at,
        "input_source": "operator" if is_operator else "other",
        "reply": None,
        "entry_kind": "turn",
    }
    if not is_operator:
        entry["input_origin"] = record.from_principal
        if record.from_alias is not None and record.from_alias > 0:
            entry["input_sender_alias"] = str(record.from_alias)
    if (parsed_quote := parse_external_quote(record.quote_json)) is not None:
        entry["quote"] = parsed_quote.model_dump(mode="json")
    if attached:
        entry.update(_work_span_fields(attached, active=is_running))
    return entry


def _build_reply_timeline_entry(
    record: ExternalReplyItem,
    seq_id: int,
    attached: Sequence[ExternalWorkStepItem],
    *,
    publication_id: int | None,
) -> dict[str, object]:
    reply_entry: dict[str, object] = {
        "inbox_id": seq_id,
        "inbox_id_decimal": str(seq_id),
        "generation": 0,
        "status": "completed",
        "input": "",
        "input_source": "other",
        "reply": record.content if publication_id is not None else None,
        "reply_created_at": record.created_at,
        "publication_id_decimal": None if publication_id is None else str(publication_id),
        "entry_kind": "display_to_user",
        "display_id": record.id,
        "suggestions": list(record.suggestions) if publication_id is not None else [],
    }
    if attached:
        reply_entry.update(_work_span_fields(attached, active=False))
    return reply_entry


def _build_unlinked_timeline_entry(record: _UnlinkedWorkTurn, seq_id: int) -> dict[str, object]:
    is_running = any(s.activity_pending is True for s in record.steps)
    entry: dict[str, object] = {
        "inbox_id": seq_id,
        "inbox_id_decimal": str(seq_id),
        "generation": 0,
        "status": "running" if is_running else "completed",
        "input": "",
        "input_source": "other",
        "reply": None,
        "entry_kind": "display_to_user",
    }
    entry.update(_work_span_fields(record.steps, active=is_running))
    return entry


def external_timeline_entries(
    conn: Connection, agent_uuid: str
) -> tuple[list[dict[str, object]], dict[int, int]]:
    inbox_rows = object_sequence(
        conn.execute(
            "SELECT id, agent_uuid, from_principal, from_alias, content, operation_key, created_at, acked_at, quote_json FROM external_agent_inbox WHERE agent_uuid = ? ORDER BY id ASC",
            (agent_uuid,),
        ).fetchall()
    )
    reply_rows = object_sequence(
        conn.execute(
            "SELECT id, agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at FROM external_agent_replies WHERE agent_uuid = ? ORDER BY id ASC",
            (agent_uuid,),
        ).fetchall()
    )
    inbox_items = [ExternalInboxItem.from_row(raw) for raw in inbox_rows]
    reply_items = [ExternalReplyItem.from_row(raw) for raw in reply_rows]
    store = ExternalAgentStore()
    pub_ids = store.visible_publication_ids(conn, agent_uuid)
    work_rows = store.list_work_steps(conn, agent_uuid)
    steps_by_inbox, steps_by_reply, unlinked_turns = _group_work_steps_for_timeline(
        work_rows, inbox_items, reply_items
    )
    reply_inbox_ids = {rep.inbox_id for rep in reply_items if rep.inbox_id is not None}

    events: list[
        tuple[str, int, int, ExternalInboxItem | ExternalReplyItem | _UnlinkedWorkTurn]
    ] = [
        *((item.created_at, 0, item.id, item) for item in inbox_items),
        *((rep.created_at, 1, rep.id, rep) for rep in reply_items),
        *((turn.anchor_time, 2, turn.steps[0].id, turn) for turn in unlinked_turns),
    ]
    events.sort(key=lambda entry: (entry[0], entry[1], entry[2]))

    entries: list[dict[str, object]] = []
    inbox_id_to_seq: dict[int, int] = {}
    for seq_id, (_, _, _, record) in enumerate(events, start=1):
        if isinstance(record, ExternalInboxItem):
            inbox_id_to_seq[record.id] = seq_id
            entries.append(
                _build_inbox_timeline_entry(
                    record, seq_id, steps_by_inbox.get(record.id, []), reply_inbox_ids
                )
            )
        elif isinstance(record, ExternalReplyItem):
            entries.append(
                _build_reply_timeline_entry(
                    record,
                    seq_id,
                    steps_by_reply.get(record.id, []),
                    publication_id=pub_ids.get(record.id),
                )
            )
        else:
            entries.append(_build_unlinked_timeline_entry(record, seq_id))
    return entries, inbox_id_to_seq


class ExternalHttpBridge(Protocol):
    store: ExternalAgentStore
    hub: EventHub
    external_watch: ExternalWatch

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...
    def now_iso(self) -> str: ...
    def resolve_external(self, target: int | str) -> ExternalAgentRecord | None: ...
    def list_targets_for(self, agent_uuid: str) -> tuple[SubscriptionTarget, ...]: ...
    def list_node_roster(self, *, live: bool) -> list[dict[str, object]]: ...


def _publish_inbox_event(
    bridge: ExternalHttpBridge,
    ext: ExternalAgentRecord,
    *,
    db_inbox_id: int,
    from_principal: str,
    content: str,
    operation_key: str,
    created_at: str,
) -> None:
    payload: dict[str, object] = {
        "inbox_id": db_inbox_id,
        "agent_alias": ext.alias,
        "from_principal": from_principal,
        "from_alias": None,
        "content": content,
        "operation_key": operation_key,
        "created_at": created_at,
    }
    targets = bridge.list_targets_for(ext.uuid)
    with suppress(RuntimeError):
        loop = asyncio.get_running_loop()
        if loop.is_running():
            _ = loop.call_soon_threadsafe(
                bridge.hub.queue_webhook_publish,
                "inbox_message",
                ext.uuid,
                payload,
                targets,
            )
            return
    _ = bridge.hub.record_event("inbox_message", ext.uuid, payload)


def _slice_desc_timeline(
    entries_asc: list[dict[str, object]],
    query: OperatorTimelinePage,
    now_iso: Callable[[], str],
) -> dict[str, object]:
    ordered = list(reversed(entries_asc))
    if query.before_id is not None:
        before_id = query.before_id
        ordered = [
            row
            for row in ordered
            if isinstance(row["inbox_id"], int) and row["inbox_id"] < before_id
        ]
    sliced = ordered[: query.limit]
    next_before = sliced[-1]["inbox_id"] if len(ordered) > query.limit and sliced else None
    result: dict[str, object] = {"entries": sliced, "next_before_id": next_before}
    if query.before_prior_id == "latest" and query.before_id is None:
        result["server_now"] = now_iso()
    return result


def _slice_asc_timeline(
    entries_asc: list[dict[str, object]], query: OperatorTimelinePage
) -> dict[str, object]:
    filtered = [
        row
        for row in entries_asc
        if isinstance(row["inbox_id"], int) and row["inbox_id"] > query.after_id
    ]
    sliced = filtered[: query.limit]
    next_after = sliced[-1]["inbox_id"] if len(filtered) > query.limit and sliced else None
    return {"entries": sliced, "next_after_id": next_after}


async def _handle_timeline(
    bridge: ExternalHttpBridge, ext: ExternalAgentRecord, agent_uuid: UUID, raw: bytes
) -> JSONAnswer:
    decoded = _RAW_JSON.validate_json(raw)
    if is_object_dict(decoded) and "watch" in decoded:
        watch_req = OperatorScopedWatch.model_validate_json(raw)
        if watch_req.agent != agent_uuid:
            raise ValueError("operator watch targets a different Agent")
        try:
            page = await bridge.external_watch.wait(agent_uuid, 0, watch_req.watch.cursor)
        except ConnectionError:
            return operator_json(503, {"error": "live Chat watch is unavailable"})
        return 200, page.model_dump_json().encode(), "application/json"

    query = OperatorTimelinePage.model_validate_json(raw)
    if query.agent != agent_uuid:
        raise ValueError("operator timeline targets a different Agent")
    if query.scope_generation is not None and query.scope_generation != 0:
        return operator_json(409, {"error": "external agent timeline scope changed"})
    if query.before_prior_id is not None and query.before_prior_id != "latest":
        return operator_json(200, {"entries": [], "next_before_id": None})
    descending = query.order == "desc"
    if (descending and "after_id" in query.model_fields_set) or (
        not descending and query.before_id is not None
    ):
        raise ValueError("timeline cursor must match its order")

    def read_page() -> dict[str, object]:
        with bridge.open_db(read_only=True) as conn:
            entries_asc, _ = external_timeline_entries(conn, ext.uuid)
        if descending:
            return _slice_desc_timeline(entries_asc, query, bridge.now_iso)
        return _slice_asc_timeline(entries_asc, query)

    return operator_json(200, await asyncio.to_thread(read_page))


async def _handle_question_action(
    bridge: ExternalHttpBridge,
    ext: ExternalAgentRecord,
    agent_uuid: UUID,
    action: str,
    raw: bytes,
) -> JSONAnswer:
    if action == "questions":

        def read_qs() -> list[dict[str, object]]:
            with bridge.open_db(read_only=True) as conn:
                open_qs = bridge.store.list_open_questions(conn, ext.uuid)
            return [q.model_dump(mode="json") for q in open_qs]

        return operator_json(200, {"open": await asyncio.to_thread(read_qs)})

    ans_req = OperatorAnswerQuestions.model_validate_json(raw)
    if ans_req.agent != agent_uuid:
        raise ValueError("operator questions target a different Agent")
    now_iso = bridge.now_iso()

    def apply_answers() -> tuple[int, int, bool, str] | list[dict[str, object]]:
        with bridge.open_db() as conn:
            res = bridge.store.answer_questions(
                conn,
                agent_uuid=ext.uuid,
                body=ans_req.answers,
                operation_key=ans_req.operation_key,
                from_principal="user",
                now=now_iso,
            )
            if isinstance(res, list):
                return [q.model_dump(mode="json") for q in res]
            db_id, inserted = res
            entries_asc, id_map = external_timeline_entries(conn, ext.uuid)
            content = ""
            seq_id = id_map.get(db_id, db_id)
            for row in entries_asc:
                if row.get("inbox_id") == seq_id and isinstance(row.get("input"), str):
                    content = str(row["input"])
                    break
            return db_id, seq_id, inserted, content

    outcome = await asyncio.to_thread(apply_answers)
    if isinstance(outcome, list):
        return operator_json(409, {"code": "questions_changed", "open": outcome})
    db_id, seq_id, inserted, content = outcome
    if inserted:
        _publish_inbox_event(
            bridge,
            ext,
            db_inbox_id=db_id,
            from_principal="user",
            content=content,
            operation_key=ans_req.operation_key,
            created_at=now_iso,
        )
        bridge.external_watch.publish(agent_uuid)
    return operator_json(
        200,
        {
            "agent": ext.uuid,
            "generation": 0,
            "operation_key": ans_req.operation_key,
            "inbox_id": seq_id,
        },
    )


async def _handle_chat_view(
    bridge: ExternalHttpBridge,
    ext: ExternalAgentRecord,
    agent_uuid: UUID,
    action: str,
    raw: bytes,
) -> JSONAnswer:
    submission = ChatViewSubmission.model_validate_json(raw)
    if submission.agent != agent_uuid or submission.command.action != action:
        raise ValueError("operator view change differs from its scoped action")
    now_iso = bridge.now_iso()

    def apply_view() -> dict[str, object]:
        with bridge.open_db() as conn:
            view = bridge.store.write_chat_view(conn, ext.uuid, submission.command, now=now_iso)
        return view.model_dump(mode="json")

    view_payload = await asyncio.to_thread(apply_view)
    bridge.external_watch.publish(agent_uuid)
    return operator_json(
        200,
        {
            "agent": ext.uuid,
            "generation": 0,
            "operation_key": submission.command.operation_key,
            "chat_view": view_payload,
        },
    )


async def handle_external_http_action(
    bridge: ExternalHttpBridge | None,
    action: str,
    agent_uuid: UUID,
    raw: bytes,
    *,
    expected_generation: int | None = None,
) -> JSONAnswer | None:
    if bridge is None:
        return None
    ext = await asyncio.to_thread(bridge.resolve_external, str(agent_uuid))
    if ext is None:
        return None
    if expected_generation is not None and expected_generation != 0:
        return operator_json(409, {"error": "external agent placement generation changed"})

    if action == "timeline":
        return await _handle_timeline(bridge, ext, agent_uuid, raw)

    if action == "send":
        msg = OperatorSubmit.model_validate_json(raw)
        if msg.agent != agent_uuid:
            raise ValueError("operator input targets a different Agent")
        op_key = OperationKey(msg.operation_key).value
        now_iso = bridge.now_iso()
        quote_json = msg.quote.model_dump_json() if msg.quote is not None else None

        def enqueue() -> tuple[int, int, bool] | None:
            with bridge.open_db() as conn:
                if msg.quote is not None:
                    entries_before, id_map_before = external_timeline_entries(conn, ext.uuid)
                    checked = check_external_send_quote(
                        conn, entries_before, id_map_before, ext.uuid, op_key, msg.quote
                    )
                    if checked is None or isinstance(checked, tuple):
                        return checked
                item, inserted = bridge.store.enqueue_inbox(
                    conn,
                    agent_uuid=ext.uuid,
                    from_principal="user",
                    from_alias=None,
                    content=msg.content,
                    operation_key=op_key,
                    now=now_iso,
                    quote_json=quote_json,
                )
                _, id_map = external_timeline_entries(conn, ext.uuid)
            return item.id, id_map.get(item.id, item.id), inserted

        result = await asyncio.to_thread(enqueue)
        if result is None:
            return operator_json(
                409, {"code": "quote_unavailable", "error": "The quoted message is unavailable"}
            )
        db_id, seq_id, inserted = result
        if inserted:
            _publish_inbox_event(
                bridge,
                ext,
                db_inbox_id=db_id,
                from_principal="user",
                content=quoted_context(msg.content, msg.quote),
                operation_key=op_key,
                created_at=now_iso,
            )
            bridge.external_watch.publish(agent_uuid)
        return operator_json(
            200,
            {
                "agent": ext.uuid,
                "generation": 0,
                "operation_key": op_key,
                "inbox_id": seq_id,
                "inserted": inserted,
            },
        )

    if is_chat_view_action(action):
        return await _handle_chat_view(bridge, ext, agent_uuid, action, raw)

    if action in {"questions", "answer_questions"}:
        return await _handle_question_action(bridge, ext, agent_uuid, action, raw)

    if action == "steps":

        def read_steps() -> AgentStepsSnapshot:
            with bridge.open_db(read_only=True) as conn:
                return bridge.store.read_steps(conn, ext.uuid).to_snapshot()

        return operator_json(200, (await asyncio.to_thread(read_steps)).model_dump(mode="json"))

    return operator_json(404, {"error": f"action {action!r} is not supported for external agents"})


def wrap_live_roster_handler(
    bridge: ExternalHttpBridge | None, base_handler: RouteHandler
) -> RouteHandler:
    if bridge is None:
        return base_handler

    async def handle(body: bytes) -> JSONAnswer:
        status, payload_bytes, content_type = await base_handler(body)
        if status != 200:
            return status, payload_bytes, content_type
        parsed = _RAW_JSON.validate_json(payload_bytes)
        if not is_object_dict(parsed):
            return status, payload_bytes, content_type
        raw_agents = parsed.get("agents")
        agents_list = list(raw_agents) if is_object_list(raw_agents) else []
        seen = {row.get("agent") for row in agents_list if is_object_dict(row) and row.get("agent")}
        ext_rows = await asyncio.to_thread(bridge.list_node_roster, live=True)
        for ext_row in ext_rows:
            if ext_row.get("agent") not in seen:
                agents_list.append(ext_row)
        out = dict(parsed)
        out["agents"] = agents_list
        return 200, canonical_json(out), "application/json"

    return handle


def wrap_scoped_handler(
    bridge: ExternalHttpBridge | None,
    fallback: RouteHandler,
    error_wrap: Callable[[Callable[[bytes], Awaitable[JSONAnswer]]], RouteHandler],
) -> RouteHandler:
    if bridge is None:
        return fallback

    async def handle(body: bytes) -> JSONAnswer:
        call = ScopedOperatorCall.model_validate_json(body)
        if call.values.get("agent") != str(call.agent):
            raise ValueError("operator request targets a different Agent")
        ext = await handle_external_http_action(
            bridge,
            call.action,
            call.agent,
            canonical_json(dict[str, object](call.values)),
            expected_generation=call.generation,
        )
        return await fallback(body) if ext is None else ext

    return error_wrap(handle)
