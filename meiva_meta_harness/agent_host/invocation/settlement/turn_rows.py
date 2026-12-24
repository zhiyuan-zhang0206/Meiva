"""The timeline rows of a settled turn: its steps, its reply and how it ended.

The turn itself is in `projection_store`. Nothing here decides anything: the rows can be written
again from the turn and its record, and writing them twice changes nothing.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnStatus,
    ProjectionGap,
    ProviderTurn,
    normalize_projected_timestamp,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.timeline_display import (
    has_final_row,
    show_notice,
)
from meiva_meta_harness.domain.timeline.mapping import (
    projection_gap_item_write,
    publication_item_write,
    timeline_item_write_from_item,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import PublicationMode

_STORE = TimelineStoreV4()
_TOOL_CALL_PREFIXES = ("tool_call:",)
_TOOL_OUTPUT_PREFIXES = ("tool_call_output:",)


def _strip_prefix(value: str, prefixes: tuple[str, ...]) -> str | None:
    for prefix in prefixes:
        if value.startswith(prefix):
            return value[len(prefix) :]
    return None


def _coerce_harness(value: str) -> Harness | None:
    try:
        return Harness(value)
    except ValueError:
        return None


def _step_row_id(conn: Connection, turn: ProjectedTurn, item_id: str, kind: str) -> str:
    """The step's own ID, which its live row has whether that is written before or after this one.

    Only a step whose ID another projected turn already used gets an ID that names its turn."""
    named = f"turn:{turn.turn_key}:{item_id}"
    if _STORE.get_item(conn, named) is not None:
        return named
    existing = _STORE.get_item(conn, item_id)
    if existing is None:
        return item_id
    if existing.kind.value != kind:
        return named
    if existing.turn_id != turn.turn_key and has_final_row(conn, item_id):
        return named
    return item_id


def _turn_reply_item_id(turn: ProjectedTurn, source_key: str) -> str:
    return f"turn:{turn.turn_key}:reply:{sha256(source_key.encode()).hexdigest()[:16]}"


@dataclass(frozen=True, slots=True)
class BridgeRows:
    """The rows of an attached session. Their names say so, and not their `meta`."""

    prefix: str
    session_id: str


def later_turns(conn: Connection, turn_key: str) -> tuple[ProviderTurn, ...]:
    """The turns that came after a recorded one, with the one that runs now.

    Turns do not overlap, so one time of each tells their order, and a turn that starts at the time
    at which another ends comes after it. The order in which the Host recorded them decides only
    when their times do not."""
    rows = conn.execute(
        """
        WITH turns AS (
            SELECT turn_key, rowid AS place, json_extract(result_json, '$.session_id') AS session,
                json_extract(result_json, '$.provider_turn_id') AS turn,
                COALESCE(started_at, ended_at) AS began, COALESCE(ended_at, started_at) AS ended,
                started_at IS NOT NULL AS starts
            FROM host_projected_turns
        ),
        own AS (SELECT * FROM turns WHERE turn_key = ?)
        SELECT t.session, t.turn FROM turns AS t, own
        WHERE CASE
            WHEN (t.began, t.ended, t.starts) > (own.began, own.ended, own.starts) THEN 1
            WHEN (t.began, t.ended, t.starts) < (own.began, own.ended, own.starts) THEN 0
            ELSE t.place > own.place END
        UNION ALL
        SELECT session_id, provider_turn_id FROM host_open_turn WHERE EXISTS (SELECT 1 FROM own)
        """,
        (turn_key,),
    )
    turns: list[ProviderTurn] = []
    for row in object_sequence(rows.fetchall()):
        match row:
            case ((str() | None) as session, str() as turn):
                turns.append(ProviderTurn(session, turn))
            case _:
                raise ValueError("Malformed projected turn")
    return tuple(turns)


def first_row_of(
    conn: Connection,
    turns: Sequence[ProviderTurn],
    *,
    after_seq: int,
    bridge: BridgeRows | None = None,
) -> int | None:
    """The first row of these turns that stands after `after_seq`.

    A row counts when it names its turn and its session, or is an input that such a turn took, and
    when it has its place: an input that still waits gets one when a turn takes it."""
    if not turns:
        return None
    found = conn.execute(
        """
        WITH turns AS MATERIALIZED (
            SELECT json_extract(value, '$[0]') AS session, json_extract(value, '$[1]') AS turn
            FROM json_each(?)
        ),
        inputs AS MATERIALIZED (
            SELECT i.inbox_id FROM turns JOIN host_projected_turns AS t
                ON json_extract(t.result_json, '$.provider_turn_id') = turns.turn
                AND json_extract(t.result_json, '$.session_id') = turns.session
            JOIN host_projected_turn_inputs AS i USING (turn_key)
            UNION SELECT i.value FROM turns JOIN host_open_turn AS o
                ON o.provider_turn_id = turns.turn AND o.session_id IS turns.session,
                json_each(o.inbox_ids) AS i
        )
        SELECT seq FROM timeline_items
        WHERE seq > ? AND status <> 'pending' AND (
            inbox_id IN inputs OR (
                COALESCE(
                    json_extract(meta_json, '$.session_id'),
                    CASE WHEN COALESCE(source_key, item_id) GLOB ? THEN ? END
                ),
                json_extract(meta_json, '$.provider_turn_id')
            ) IN turns
        )
        ORDER BY seq LIMIT 1
        """,
        (
            json.dumps([(turn.session_id, turn.provider_turn_id) for turn in turns]),
            after_seq,
            None if bridge is None else f"{bridge.prefix}*",
            None if bridge is None else bridge.session_id,
        ),
    )
    match object_of(found.fetchone):
        case None:
            return None
        case (int() as seq,):
            return seq
        case _:
            raise ValueError("Malformed timeline place")


def _status_row_id(turn: ProjectedTurn) -> str:
    return f"turn:{turn.turn_key}:status"


def lacks_status_row(conn: Connection, turn: ProjectedTurn) -> bool:
    """Whether the row of `write_status_row` is still to be written."""
    return (
        turn.status is not ProjectedTurnStatus.COMPLETED
        and _STORE.get_item(conn, _status_row_id(turn)) is None
    )


def write_status_row(conn: Connection, stored: ProjectedTurn, before_seq: int | None) -> None:
    """Say how a turn ended that did not complete."""
    if stored.status is ProjectedTurnStatus.COMPLETED:
        return
    status = (
        TimelineItemStatus.FAILED
        if stored.status is ProjectedTurnStatus.FAILED
        else TimelineItemStatus.INTERRUPTED
    )
    meta_fields: dict[str, object] = {}
    if stored.failure_reason is not None:
        meta_fields["failure_reason"] = stored.failure_reason.value
    if stored.failure_detail is not None:
        meta_fields["failure_detail"] = stored.failure_detail
    harness = _coerce_harness(stored.result.harness)
    if harness is not None:
        meta_fields["harness"] = harness
    if stored.result.session_id:
        meta_fields["session_id"] = stored.result.session_id
    if stored.result.provider_turn_id:
        meta_fields["provider_turn_id"] = stored.result.provider_turn_id
    payload = stored.failure_detail or f"Turn {stored.status.value}."
    _ = _STORE.upsert_item(
        conn,
        TimelineItemWrite(
            item_id=_status_row_id(stored),
            turn_id=stored.turn_key,
            kind=TimelineItemKind.SYSTEM_NOTE,
            status=status,
            note_type="platform_notice",
            note_harness=None,
            source=f"status:{stored.status.value}",
            show_timestamp=True,
            payload=payload,
            created_at=stored.ended_at or stored.started_at,
            started_at=stored.started_at,
            ended_at=stored.ended_at,
            meta=TimelineItemMeta.model_validate(meta_fields),
        ),
        before_seq=before_seq,
    )


def write_input_rows(
    conn: Connection, stored: ProjectedTurn, inbox_ids: Sequence[int], before_seq: int | None
) -> None:
    """Close the input rows of a turn. One that still waited goes to the end, or directly before
    the row at `before_seq`."""
    successor = None if before_seq is None else _STORE.get_item_by_seq(conn, before_seq)
    target = (
        TimelineItemStatus.COMPLETED
        if stored.status is ProjectedTurnStatus.COMPLETED
        else (
            TimelineItemStatus.FAILED
            if stored.status is ProjectedTurnStatus.FAILED
            else TimelineItemStatus.INTERRUPTED
        )
    )
    for inbox_id in inbox_ids:
        existing = _STORE.get_item_by_inbox_id(conn, inbox_id)
        if existing is None:
            continue
        if existing.status in (TimelineItemStatus.COMPLETED, TimelineItemStatus.FAILED):
            continue
        _ = _STORE.upsert_item(
            conn,
            _item_v4_to_write(
                existing,
                turn_id=stored.turn_key,
                status=target,
                ended_at=stored.ended_at or existing.ended_at,
            ),
            promote_to_tail=existing.status is TimelineItemStatus.PENDING,
        )
        if successor is not None and existing.status is TimelineItemStatus.PENDING:
            _STORE.move_before(conn, existing.item_id, successor.item_id)


def _item_v4_to_write(
    existing: TimelineItemV4,
    *,
    turn_id: str | None = None,
    status: TimelineItemStatus | None = None,
    ended_at: str | None = None,
) -> TimelineItemWrite:
    return TimelineItemWrite(
        item_id=existing.item_id,
        turn_id=turn_id if turn_id is not None else existing.turn_id,
        parent_item_id=existing.parent_item_id,
        kind=existing.kind,
        status=status if status is not None else existing.status,
        note_type=existing.note_type,
        note_harness=existing.note_harness,
        source=existing.source,
        show_timestamp=existing.show_timestamp,
        payload=existing.payload,
        body_state=existing.body_state,
        created_at=existing.created_at,
        started_at=existing.started_at,
        ended_at=ended_at,
        inbox_id=existing.inbox_id,
        meta=existing.meta,
    )


def _outputs_after_calls(steps: Sequence[TimelineItem]) -> list[TimelineItem]:
    """Put each output right after its own call, where its live row is.

    A record of calls that ran in parallel holds all of the calls first."""
    calls = {_strip_prefix(item.item_id, _TOOL_CALL_PREFIXES) for item in steps}
    outputs = {
        call: item
        for item in steps
        if (call := _strip_prefix(item.item_id, _TOOL_OUTPUT_PREFIXES)) is not None
        and call in calls
    }
    ordered: list[TimelineItem] = []
    for item in steps:
        if _strip_prefix(item.item_id, _TOOL_OUTPUT_PREFIXES) in outputs:
            continue
        ordered.append(item)
        call = _strip_prefix(item.item_id, _TOOL_CALL_PREFIXES)
        if call in outputs:
            ordered.append(outputs[call])
    return ordered


def _with_measured_span(conn: Connection, item: TimelineItem, item_id: str) -> TimelineItem:
    """Keep the time the live row measured for a call whose record does not say when it ended."""
    if item.kind != "tool_call" or item.ended_at is not None:
        return item
    live = _STORE.get_item(conn, item_id)
    if live is None or live.ended_at is None:
        return item
    return item.model_copy(update={"started_at": live.started_at, "ended_at": live.ended_at})


def step_rows(
    conn: Connection, turn: ProjectedTurn, steps: Sequence[TimelineItem]
) -> tuple[TimelineItemV4 | None, ...]:
    """The row that each step has, from when the turn ran or from an earlier projection."""
    return tuple(
        _STORE.get_item(conn, _step_row_id(conn, turn, step.item_id, step.kind)) for step in steps
    )


def write_step_rows(
    conn: Connection,
    stored: ProjectedTurn,
    work_steps: Sequence[TimelineItem],
    before_seq: int | None,
    *,
    only_shown: bool = False,
) -> None:
    """Write the steps of a turn; with `only_shown` just those that have a row."""
    calls_by_suffix: dict[str, str] = {}
    last_call: str | None = None
    harness = _coerce_harness(stored.result.harness)
    status = (
        TimelineItemStatus.COMPLETED
        if stored.status is ProjectedTurnStatus.COMPLETED
        else (
            TimelineItemStatus.FAILED
            if stored.status is ProjectedTurnStatus.FAILED
            else TimelineItemStatus.INTERRUPTED
        )
    )
    allowed_kinds = {k.value for k in TimelineItemKind}
    for item in _outputs_after_calls(work_steps):
        if item.kind not in allowed_kinds:
            continue
        item_id = _step_row_id(conn, stored, item.item_id, item.kind)
        parent_item_id: str | None = None
        if item.kind == "tool_call":
            suffix = _strip_prefix(item.item_id, _TOOL_CALL_PREFIXES)
            if suffix is not None:
                calls_by_suffix[suffix] = item_id
            last_call = item_id
        elif item.kind == "tool_call_output":
            suffix = _strip_prefix(item.item_id, _TOOL_OUTPUT_PREFIXES)
            parent_item_id = (
                calls_by_suffix.get(suffix) if suffix is not None else None
            ) or last_call
        if only_shown and _STORE.get_item(conn, item_id) is None:
            continue
        _ = _STORE.upsert_item(
            conn,
            timeline_item_write_from_item(
                _with_measured_span(conn, item, item_id),
                item_id=item_id,
                turn_id=stored.turn_key,
                parent_item_id=parent_item_id,
                status=status,
                harness=harness,
                session_id=stored.result.session_id,
                provider_turn_id=stored.result.provider_turn_id,
            ),
            before_seq=before_seq,
        )


def order_projected_rows(
    conn: Connection, turn: ProjectedTurn, steps: Sequence[TimelineItem], reply_step_id: str | None
) -> None:
    """Give the rows of a turn the order of its record.

    A step that had no live row was just added at the end, behind steps that did have one."""
    successor: str | None = None
    for step in reversed(_outputs_after_calls(steps)):
        row_id = (
            turn.reply_item_id
            if step.item_id == reply_step_id
            else _step_row_id(conn, turn, step.item_id, step.kind)
        )
        row = None if row_id is None else _STORE.get_item(conn, row_id)
        if row_id is None or row is None or row.turn_id != turn.turn_key:
            continue
        if successor is not None:
            _STORE.move_before(conn, row_id, successor)
        successor = row_id


def attach_projected_reply_publication(
    conn: Connection,
    turn: ProjectedTurn,
    *,
    mode: PublicationMode,
    created_at: datetime,
    reply_text: str | None = None,
    preferred_item_id: str | None = None,
    before_seq: int | None = None,
) -> ProjectedTurn:
    """Materialize a completed turn's reply directly into `timeline_items`."""
    if turn.status is not ProjectedTurnStatus.COMPLETED:
        raise ValueError("Only a completed projected turn can publish a reply")
    current = read_projected_turn(conn, turn.turn_key)
    if current is None or current.status is not ProjectedTurnStatus.COMPLETED:
        raise ValueError("A projected reply needs its completed turn")
    if current.reply_item_id is not None:
        return current
    source_key = f"meiva.projected-turn-reply.v1:{turn.turn_key}"
    reply_item_id = (
        _turn_reply_item_id(current, source_key)
        if preferred_item_id is None
        else _step_row_id(
            conn, current, preferred_item_id, TimelineItemKind.ASSISTANT_MESSAGE.value
        )
    )
    text = reply_text if reply_text is not None else current.result.meiva_reply
    available = text is not None
    item = _STORE.upsert_item(
        conn,
        publication_item_write(
            item_id=reply_item_id,
            source_key=source_key,
            content=text if text is not None else "",
            created_at=created_at,
            reply_mode=mode,
            turn_id=current.turn_key,
            harness=_coerce_harness(current.result.harness),
            session_id=current.result.session_id,
            provider_turn_id=current.result.provider_turn_id,
            status=TimelineItemStatus.COMPLETED,
            body_state=TimelineBodyState.AVAILABLE if available else TimelineBodyState.UNAVAILABLE,
        ),
        before_seq=before_seq,
    )
    _ = conn.execute(
        "UPDATE host_projected_turns SET reply_item_id = ? WHERE turn_key = ?",
        (item.item_id, current.turn_key),
    )
    return replace(current, reply_item_id=item.item_id)


def record_projection_gap(conn: Connection, gap: ProjectionGap) -> None:
    gap_key = sha256(
        f"{gap.harness}\0{gap.session_id or ''}\0{gap.source_ref}".encode()
    ).hexdigest()
    observed = normalize_projected_timestamp(gap.observed_at, "observed_at")
    if observed is None:
        raise ValueError("A projection gap needs its observation timestamp")
    detail = (
        f"Part of the {gap.harness} record could not be used, so a reply may be missing here. "
        f"The record itself was not changed. Reason: {gap.detail}"
    )
    _ = show_notice(
        conn,
        projection_gap_item_write(
            gap_key=gap_key,
            harness=gap.harness,
            session_id=gap.session_id,
            source_ref=gap.source_ref,
            detail=detail,
            observed_at=observed,
        ),
    )
