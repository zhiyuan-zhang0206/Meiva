"""SQLite cache for projected turns backed by Timeline v4 `timeline_items`.

One row per closed turn in `host_projected_turns`, keyed by record identity, plus input
attribution and projection gaps. Work steps and materialized replies are written directly into
`timeline_items` via `TimelineStoreV4` in real occurrence order with zero pre-reserved empty
`tool_call_output` rows.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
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
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionFollow,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    normalize_projected_timestamp,
    projection_gap,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    expand_members,
    read_delivery_batches,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import settle_open_turn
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


def _require_transaction(conn: Connection, operation: str) -> None:
    if not conn.in_transaction:
        raise ValueError(f"{operation} requires the current transaction")


def _normalized_turn(turn: ProjectedTurn) -> ProjectedTurn:
    return replace(
        turn,
        started_at=normalize_projected_timestamp(turn.started_at, "started_at"),
        ended_at=normalize_projected_timestamp(turn.ended_at, "ended_at"),
    )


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


def _turn_item_id(turn: ProjectedTurn, item: TimelineItem) -> str:
    return f"turn:{turn.turn_key}:{item.item_id}"


def _live_reusable_item_id(
    conn: Connection, turn: ProjectedTurn, item_id: str, kind: str
) -> str | None:
    existing = _STORE.get_item(conn, item_id)
    if existing is None or existing.kind.value != kind:
        return None
    if existing.turn_id is None or existing.turn_id == turn.turn_key:
        return existing.item_id
    # Only reuse a row stamped with an ephemeral live selection (not another settled turn_key).
    other = read_projected_turn(conn, existing.turn_id)
    return existing.item_id if other is None else None


def _resolve_step_item_id(conn: Connection, turn: ProjectedTurn, item: TimelineItem) -> str:
    reused = _live_reusable_item_id(conn, turn, item.item_id, item.kind)
    return reused if reused is not None else _turn_item_id(turn, item)


def _turn_reply_item_id(turn: ProjectedTurn, source_key: str) -> str:
    return f"turn:{turn.turn_key}:reply:{sha256(source_key.encode()).hexdigest()[:16]}"


def _validate_inputs(conn: Connection, turn_key: str, inbox_ids: Sequence[int]) -> None:
    if len(set(inbox_ids)) != len(inbox_ids):
        raise ValueError("A projected turn cannot list the same inbox input twice")
    if any(type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ for inbox_id in inbox_ids):
        raise ValueError("Invalid projected turn inbox id")
    conflict = object_of(
        conn.execute(
            """
            SELECT 1 FROM host_projected_turn_inputs
            WHERE turn_key <> ? AND inbox_id IN (SELECT value FROM json_each(?))
            """,
            (turn_key, json.dumps(list(inbox_ids))),
        ).fetchone
    )
    if conflict is not None:
        raise ValueError("An inbox input cannot belong to two projected turns")


def _insert_turn(conn: Connection, stored: ProjectedTurn) -> None:
    _ = conn.execute(
        """INSERT INTO host_projected_turns (
            turn_key, origin, status, result_json, reply_item_id, failure_reason,
            failure_detail, started_at, ended_at, projection_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            stored.turn_key,
            stored.origin,
            stored.status.value,
            stored.result.model_dump_json(),
            stored.reply_item_id,
            stored.failure_reason,
            stored.failure_detail,
            stored.started_at,
            stored.ended_at,
            stored.projection_version,
        ),
    )


def _replace_interrupted(
    conn: Connection, stored: ProjectedTurn, existing: ProjectedTurn
) -> ProjectedTurn:
    reply_item_id = existing.reply_item_id or stored.reply_item_id
    if existing.reply_item_id not in (None, stored.reply_item_id) or (
        reply_item_id is not None and stored.status is not ProjectedTurnStatus.COMPLETED
    ):
        raise ValueError("A projected turn's reply item is immutable")
    _ = conn.execute(
        """
        UPDATE host_projected_turns
        SET origin = ?, status = ?, result_json = ?, reply_item_id = ?, failure_reason = ?,
            failure_detail = ?, started_at = ?, ended_at = ?, projection_version = ?
        WHERE turn_key = ?
        """,
        (
            stored.origin,
            stored.status.value,
            stored.result.model_dump_json(),
            reply_item_id,
            stored.failure_reason,
            stored.failure_detail,
            stored.started_at,
            stored.ended_at,
            stored.projection_version,
            stored.turn_key,
        ),
    )
    _ = conn.execute(
        "DELETE FROM host_projection_gaps WHERE source_ref IN (?, ?, ?)",
        (f"input:{stored.turn_key}", f"work:{stored.turn_key}", f"record:{stored.turn_key}"),
    )
    return replace(stored, reply_item_id=reply_item_id)


def _accept_closed(
    conn: Connection, stored: ProjectedTurn, existing: ProjectedTurn
) -> ProjectedTurn:
    if replace(existing, reply_item_id=None) != replace(stored, reply_item_id=None):
        raise ValueError("A projected turn is immutable")
    if stored.reply_item_id not in (None, existing.reply_item_id):
        raise ValueError("A projected turn's reply item is immutable")
    if existing.reply_item_id is None and stored.reply_item_id is not None:
        _ = conn.execute(
            "UPDATE host_projected_turns SET reply_item_id = ? WHERE turn_key = ?",
            (stored.reply_item_id, stored.turn_key),
        )
    return replace(stored, reply_item_id=existing.reply_item_id or stored.reply_item_id)


def _record_turn_status_note(conn: Connection, stored: ProjectedTurn) -> None:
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
            item_id=f"turn:{stored.turn_key}:status",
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
    )


def _mark_inputs_settled(conn: Connection, stored: ProjectedTurn, inbox_ids: Sequence[int]) -> None:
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


def _write_work_steps_v4(
    conn: Connection, stored: ProjectedTurn, work_steps: Sequence[TimelineItem]
) -> None:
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
    for item in work_steps:
        if item.kind not in allowed_kinds:
            continue
        item_id = _resolve_step_item_id(conn, stored, item)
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
        _ = _STORE.upsert_item(
            conn,
            timeline_item_write_from_item(
                item,
                item_id=item_id,
                turn_id=stored.turn_key,
                parent_item_id=parent_item_id,
                status=status,
                harness=harness,
                session_id=stored.result.session_id,
                provider_turn_id=stored.result.provider_turn_id,
            ),
        )


def write_projected_turn(
    conn: Connection,
    turn: ProjectedTurn,
    *,
    inbox_ids: Sequence[int] = (),
    work_steps: Sequence[TimelineItem] = (),
    status_note: bool = True,
) -> ProjectedTurn:
    """Insert a closed turn and project its work steps into `timeline_items`.

    `status_note=False` is for a turn whose timeline already is the provider's record."""
    _require_transaction(conn, "A projected turn")
    stored = _normalized_turn(turn)
    if stored.origin == "input" and not inbox_ids:
        raise ValueError("An input-origin turn needs at least one inbox input")
    _validate_inputs(conn, stored.turn_key, inbox_ids)
    settle_open_turn(conn, stored.result.provider_turn_id, stored.ended_at)
    existing = read_projected_turn(conn, stored.turn_key)
    if existing is None:
        _insert_turn(conn, stored)
    elif existing.status is ProjectedTurnStatus.INTERRUPTED:
        if not set(read_projected_turn_inputs(conn, stored.turn_key)).issubset(inbox_ids):
            raise ValueError("A closing turn lost previously observed inputs")
        stored = _replace_interrupted(conn, stored, existing)
        _ = conn.execute(
            "DELETE FROM host_projected_turn_inputs WHERE turn_key = ?", (stored.turn_key,)
        )
    else:
        if tuple(inbox_ids) != read_projected_turn_inputs(conn, stored.turn_key):
            raise ValueError("A closed turn's ordered input membership is immutable")
        return _accept_closed(conn, stored, existing)
    for ordinal, inbox_id in enumerate(inbox_ids):
        _ = conn.execute(
            "INSERT INTO host_projected_turn_inputs (inbox_id, turn_key, ordinal) VALUES (?, ?, ?) "
            "ON CONFLICT (inbox_id) DO NOTHING",
            (inbox_id, stored.turn_key, ordinal),
        )
    _mark_inputs_settled(conn, stored, inbox_ids)
    if status_note and stored.status is not ProjectedTurnStatus.COMPLETED:
        _record_turn_status_note(conn, stored)
    if work_steps:
        _write_work_steps_v4(conn, stored, work_steps)
    return stored


def widen_projected_turn(
    conn: Connection, turn_key: str, started_at: str | None, ended_at: str | None
) -> None:
    """Extend a closed turn's time span over record items that arrived after it closed."""
    _require_transaction(conn, "A projected turn")
    _ = conn.execute(
        """
        UPDATE host_projected_turns SET
            started_at = COALESCE(min(started_at, ?1), started_at, ?1),
            ended_at = COALESCE(max(ended_at, ?2), ended_at, ?2)
        WHERE turn_key = ?3
        """,
        (started_at, ended_at, turn_key),
    )


def write_projected_work_step(
    conn: Connection, turn_key: str, item: TimelineItem, *, ordinal: int | None = None
) -> bool:
    del ordinal
    _require_transaction(conn, "A projected Chat work item")
    turn = read_projected_turn(conn, turn_key)
    if turn is None:
        raise ValueError("Projected turn does not exist for work step")
    if item.kind not in {k.value for k in TimelineItemKind}:
        return False
    item_id = _resolve_step_item_id(conn, turn, item)
    before = _STORE.get_item(conn, item_id)
    after = _STORE.upsert_item(
        conn,
        timeline_item_write_from_item(
            item,
            item_id=item_id,
            turn_id=turn_key,
            status=TimelineItemStatus.COMPLETED,
            harness=_coerce_harness(turn.result.harness),
            session_id=turn.result.session_id,
            provider_turn_id=turn.result.provider_turn_id,
        ),
    )
    return before is None or before.rev != after.rev


def attach_projected_reply_publication(
    conn: Connection,
    turn: ProjectedTurn,
    *,
    mode: PublicationMode,
    created_at: datetime,
    reply_text: str | None = None,
    preferred_item_id: str | None = None,
) -> ProjectedTurn:
    """Materialize a completed turn's reply directly into `timeline_items`."""
    _require_transaction(conn, "A projected reply publication")
    if turn.status is not ProjectedTurnStatus.COMPLETED:
        raise ValueError("Only a completed projected turn can publish a reply")
    current = read_projected_turn(conn, turn.turn_key)
    if current is None or current.status is not ProjectedTurnStatus.COMPLETED:
        raise ValueError("A projected reply needs its completed turn")
    if current.reply_item_id is not None:
        return current
    source_key = f"meiva.projected-turn-reply.v1:{turn.turn_key}"
    reused_id = (
        None
        if preferred_item_id is None
        else _live_reusable_item_id(
            conn, current, preferred_item_id, TimelineItemKind.ASSISTANT_MESSAGE.value
        )
    )
    reply_item_id = reused_id if reused_id is not None else _turn_reply_item_id(current, source_key)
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
    )
    _ = conn.execute(
        "UPDATE host_projected_turns SET reply_item_id = ? WHERE turn_key = ?",
        (item.item_id, current.turn_key),
    )
    return replace(current, reply_item_id=item.item_id)


def record_projection_gap(conn: Connection, gap: ProjectionGap) -> None:
    _require_transaction(conn, "A projection gap")
    gap_key = sha256(
        f"{gap.harness}\0{gap.session_id or ''}\0{gap.source_ref}".encode()
    ).hexdigest()
    observed = normalize_projected_timestamp(gap.observed_at, "observed_at")
    if observed is None:
        raise ValueError("A projection gap needs its observation timestamp")
    _ = conn.execute(
        """
        INSERT INTO host_projection_gaps
            (gap_key, harness, session_id, source_ref, detail, observed_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (gap_key) DO UPDATE SET
            detail = excluded.detail,
            observed_at = excluded.observed_at
        """,
        (gap_key, gap.harness, gap.session_id, gap.source_ref, gap.detail, observed),
    )
    _ = _STORE.upsert_item(
        conn,
        projection_gap_item_write(
            gap_key=gap_key,
            harness=gap.harness,
            session_id=gap.session_id,
            source_ref=gap.source_ref,
            detail=gap.detail,
            observed_at=observed,
        ),
    )


def _projected_turn(row: object) -> ProjectedTurn:
    match row:
        case (
            str() as turn_key,
            str() as origin,
            str() as status,
            str() as result_json,
            (str() | None) as reply_item_id,
            (str() | None) as failure_reason,
            (str() | None) as failure_detail,
            (str() | None) as started_at,
            (str() | None) as ended_at,
            int() as version,
        ):
            if origin not in ("input", "harness"):
                raise ValueError("Malformed projected turn origin")
            return ProjectedTurn(
                turn_key,
                ProjectedTurnStatus(status),
                ProjectedTurnResult.model_validate_json(result_json),
                reply_item_id=reply_item_id,
                failure_reason=(
                    None if failure_reason is None else ProjectedTurnFailure(failure_reason)
                ),
                failure_detail=failure_detail,
                started_at=started_at,
                ended_at=ended_at,
                projection_version=version,
                origin=origin,
            )
        case _:
            raise ValueError("Malformed projected turn row")


def read_projected_turn(conn: Connection, turn_key: str) -> ProjectedTurn | None:
    row = object_of(
        conn.execute(
            """
            SELECT turn_key, origin, status, result_json, reply_item_id, failure_reason,
                   failure_detail, started_at, ended_at, projection_version
            FROM host_projected_turns WHERE turn_key = ?
            """,
            (turn_key,),
        ).fetchone
    )
    return None if row is None else _projected_turn(row)


def read_projected_turn_for_inbox(conn: Connection, inbox_id: int) -> ProjectedTurn | None:
    row = object_of(
        conn.execute(
            """
            SELECT t.turn_key, t.origin, t.status, t.result_json, t.reply_item_id,
                   t.failure_reason, t.failure_detail, t.started_at, t.ended_at,
                   t.projection_version
            FROM host_projected_turn_inputs i
            JOIN host_projected_turns t ON t.turn_key = i.turn_key
            WHERE i.inbox_id = ?
            """,
            (inbox_id,),
        ).fetchone
    )
    return None if row is None else _projected_turn(row)


def read_projected_turn_for_reply_item(
    conn: Connection, reply_item_id: str
) -> ProjectedTurn | None:
    row = object_of(
        conn.execute(
            """
            SELECT turn_key, origin, status, result_json, reply_item_id, failure_reason,
                   failure_detail, started_at, ended_at, projection_version
            FROM host_projected_turns WHERE reply_item_id = ?
            """,
            (reply_item_id,),
        ).fetchone
    )
    return None if row is None else _projected_turn(row)


def read_projected_turns_for_inboxes(
    conn: Connection, inbox_ids: Sequence[int]
) -> dict[int, ProjectedTurn]:
    if not inbox_ids:
        return {}
    rows = conn.execute(
        """
        SELECT i.inbox_id, t.turn_key, t.origin, t.status, t.result_json, t.reply_item_id,
               t.failure_reason, t.failure_detail, t.started_at, t.ended_at, t.projection_version
        FROM host_projected_turn_inputs i
        JOIN host_projected_turns t ON t.turn_key = i.turn_key
        WHERE i.inbox_id IN (SELECT value FROM json_each(?))
        """,
        (json.dumps(list(inbox_ids)),),
    )
    found: dict[int, ProjectedTurn] = {}
    for row in object_sequence(rows.fetchall()):
        match row:
            case (
                int() as inbox_id,
                object() as a,
                object() as b,
                object() as c,
                object() as d,
                object() as e,
                object() as f,
                object() as g,
                object() as h,
                object() as i,
                object() as j,
            ):
                found[inbox_id] = _projected_turn((a, b, c, d, e, f, g, h, i, j))
            case _:
                raise ValueError("Malformed projected turn input row")
    return found


def latest_projected_turn(
    conn: Connection,
    *,
    harness: str | None = None,
    status: ProjectedTurnStatus | None = None,
) -> ProjectedTurn | None:
    rows = object_sequence(
        conn.execute(
            """
            SELECT turn_key, origin, status, result_json, reply_item_id, failure_reason,
                   failure_detail, started_at, ended_at, projection_version
            FROM host_projected_turns
            """
        ).fetchall()
    )
    turns = [_projected_turn(row) for row in rows]
    if harness is not None:
        turns = [turn for turn in turns if turn.result.harness == harness]
    if status is not None:
        turns = [turn for turn in turns if turn.status is status]
    if not turns:
        return None
    return max(turns, key=lambda turn: (turn.ended_at or "", turn.started_at or "", turn.turn_key))


def read_projected_sessions(conn: Connection, harness: ProjectedHarness) -> tuple[str, ...]:
    rows = conn.execute(
        "SELECT DISTINCT json_extract(result_json, '$.session_id') "
        "FROM host_projected_turns WHERE json_extract(result_json, '$.harness') = ?",
        (harness,),
    )
    sessions: list[str] = []
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as session_id,):
                sessions.append(session_id)
            case _:
                raise ValueError("Malformed projected session id")
    return tuple(sorted(sessions))


def read_projected_turn_inputs(conn: Connection, turn_key: str) -> tuple[int, ...]:
    rows = conn.execute(
        "SELECT inbox_id FROM host_projected_turn_inputs WHERE turn_key = ? ORDER BY ordinal ASC",
        (turn_key,),
    )
    return tuple(_inbox_id(row) for row in object_sequence(rows.fetchall()))


def _inbox_id(row: object) -> int:
    match row:
        case (int() as inbox_id,):
            return inbox_id
        case _:
            raise ValueError("Malformed projected turn input id")


def primary_projected_input(conn: Connection, turn_key: str) -> tuple[int, str] | None:
    row = object_of(
        conn.execute(
            """
            SELECT i.inbox_id, h.inbox_operation_id
            FROM host_projected_turn_inputs i
            JOIN host_inbox h ON h.id = i.inbox_id
            WHERE i.turn_key = ? ORDER BY i.ordinal ASC LIMIT 1
            """,
            (turn_key,),
        ).fetchone
    )
    match row:
        case None:
            return None
        case (int() as inbox_id, str() as operation_id):
            return inbox_id, operation_id
        case _:
            raise ValueError("Malformed primary projected input")


def read_projection_gaps(
    conn: Connection,
    *,
    harness: ProjectedHarness | None = None,
    session_id: str | None = None,
) -> tuple[ProjectionGap, ...]:
    rows = conn.execute(
        "SELECT harness, session_id, source_ref, detail, observed_at "
        "FROM host_projection_gaps "
        "WHERE (? IS NULL OR harness = ?) AND (? IS NULL OR session_id = ?) "
        "ORDER BY observed_at ASC, gap_key ASC",
        (harness, harness, session_id, session_id),
    )
    return tuple(_projection_gap(row) for row in object_sequence(rows.fetchall()))


def projected_reply_created_at(conn: Connection, turn: ProjectedTurn) -> str | None:
    if turn.reply_item_id is None:
        return None
    item = _STORE.get_item(conn, turn.reply_item_id)
    return None if item is None else item.created_at


def has_projected_reply(conn: Connection, inbox_id: int) -> bool:
    turn = read_projected_turn_for_inbox(conn, inbox_id)
    return turn is not None and turn.reply_item_id is not None


def read_inbox_operation_ids(conn: Connection) -> dict[str, int]:
    rows = conn.execute("SELECT inbox_operation_id, id FROM host_inbox")
    mapping: dict[str, int] = {}
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as operation_id, int() as inbox_id):
                mapping[operation_id] = inbox_id
            case _:
                raise ValueError("Malformed host inbox identity")
    return mapping


def record_input_keys(conn: Connection) -> tuple[str, ...]:
    return (*read_inbox_operation_ids(conn), *read_delivery_batches(conn))


def clear_projected_session(conn: Connection, harness: ProjectedHarness, session_id: str) -> None:
    _require_transaction(conn, "A projected session rebuild")
    rows = conn.execute(
        """
        SELECT turn_key FROM host_projected_turns
        WHERE json_extract(result_json, '$.harness') = ?
          AND json_extract(result_json, '$.session_id') = ?
        """,
        (harness, session_id),
    )
    keys = [_turn_key(row) for row in object_sequence(rows.fetchall())]
    if keys:
        payload = json.dumps(keys)
        _ = conn.execute(
            "DELETE FROM host_projected_turn_inputs "
            "WHERE turn_key IN (SELECT value FROM json_each(?))",
            (payload,),
        )
        _ = conn.execute(
            "DELETE FROM host_projected_turns WHERE turn_key IN (SELECT value FROM json_each(?))",
            (payload,),
        )
    _ = conn.execute(
        "DELETE FROM host_projection_gaps WHERE harness = ? AND session_id = ?",
        (harness, session_id),
    )


def _turn_key(row: object) -> str:
    match row:
        case (str() as turn_key,):
            return turn_key
        case _:
            raise ValueError("Malformed projected turn key")


def _clear_rebuild_sessions(
    conn: Connection, scan: RecordScan, session: tuple[ProjectedHarness, str] | None
) -> None:
    sessions: set[tuple[ProjectedHarness, str]] = set()
    for gap in scan.gaps:
        if gap.session_id is not None:
            sessions.add((gap.harness, gap.session_id))
    for turn in scan.turns:
        sessions.add((turn.result.harness, turn.result.session_id))
    if session is not None:
        sessions.add(session)
    for harness, session_id in sessions:
        clear_projected_session(conn, harness, session_id)


def _persist_observed(
    conn: Connection,
    observed: TurnObservation,
    operations: Mapping[str, int],
    batches: Mapping[str, tuple[int, ...]],
    work: Mapping[str, tuple[TimelineItem, ...]],
    now: datetime | None,
    reply_item_id: str | None,
) -> tuple[str | None, ProjectionGap | None]:
    turn = ProjectedTurn(
        observed.turn_key,
        observed.status,
        observed.result,
        reply_item_id,
        observed.failure_reason,
        observed.failure_detail,
        observed.started_at,
        observed.ended_at,
        origin=observed.origin,
    )
    try:
        mapped = expand_members(observed, batches, operations)
        previous = read_projected_turn(conn, turn.turn_key)
        updated = write_projected_turn(
            conn, turn, inbox_ids=mapped, work_steps=work.get(turn.turn_key, ())
        )
    except ValueError as error:
        if now is None:
            raise
        gap = projection_gap(
            observed.result.harness,
            observed.result.session_id,
            f"input:{observed.turn_key}",
            f"{type(error).__name__}: {error}",
            now,
        )
        return None, gap
    return turn.turn_key if previous is None or previous != updated else None, None


def persist_record_scan(
    conn: Connection,
    scan: RecordScan,
    *,
    work_steps: Mapping[str, tuple[TimelineItem, ...]] | None = None,
    inbox_ids: Mapping[str, int] | None = None,
    rebuild: bool = False,
    session: tuple[ProjectedHarness, str] | None = None,
    now: datetime | None = None,
) -> ProjectionFollow:
    """Write a scanned record into the projected-turn store in the caller's transaction."""
    _require_transaction(conn, "Persisting a record scan")
    reply_items: dict[str, str] = {}
    if rebuild:
        for observed in scan.turns:
            previous = read_projected_turn(conn, observed.turn_key)
            if previous is not None and previous.reply_item_id is not None:
                if observed.status is not ProjectedTurnStatus.COMPLETED:
                    raise ValueError("A recorded reply requires its completed turn")
                reply_items[observed.turn_key] = previous.reply_item_id
        _clear_rebuild_sessions(conn, scan, session)
    operations = read_inbox_operation_ids(conn) if inbox_ids is None else dict(inbox_ids)
    batches = read_delivery_batches(conn)
    work: Mapping[str, tuple[TimelineItem, ...]] = {} if work_steps is None else work_steps
    written: list[str] = []
    gaps: list[ProjectionGap] = []
    for observed in scan.turns:
        key, gap = _persist_observed(
            conn, observed, operations, batches, work, now, reply_items.get(observed.turn_key)
        )
        if key is not None:
            written.append(key)
        if gap is not None:
            gaps.append(gap)
    for gap in (*scan.gaps, *gaps):
        record_projection_gap(conn, gap)
    return ProjectionFollow(tuple(written), (*scan.gaps, *gaps))


def _projection_gap(row: object) -> ProjectionGap:
    match row:
        case (
            str() as harness,
            (str() | None) as session_id,
            str() as source_ref,
            str() as detail,
            str() as observed_at,
        ):
            match harness:
                case "claude_code" | "codex" | "antigravity" | "meiva":
                    target: ProjectedHarness = harness
                case _:
                    raise ValueError("Malformed projection gap harness")
            return ProjectionGap(target, session_id, source_ref, detail, observed_at)
        case _:
            raise ValueError("Malformed projection gap row")
