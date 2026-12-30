"""The closed turns of an Agent: one row per turn in `host_projected_turns`, keyed by record
identity, and the inputs that each turn took. This settles the inputs.

The timeline shows these turns (`delivery_projection`), and nothing here reads or writes it.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from sqlite3 import Connection
from typing import Final

from base.api_contracts.runtime.events import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProviderTurn,
    normalize_projected_timestamp,
    provider_failure_detail,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    read_delivery_batches,
)
from mmhr.agent_host.invocation.settlement.open_turn import close_open_turn

# `projection_version` of a turn that still has something to publish, and of one that has not. Older
# releases wrote 1 or 2, always in one transaction with the rows of the turn.
_TO_PUBLISH: Final = 3
_PUBLISHED: Final = 2


def _require_transaction(conn: Connection, operation: str) -> None:
    if not conn.in_transaction:
        raise ValueError(f"{operation} requires the current transaction")


def _normalized_turn(turn: ProjectedTurn) -> ProjectedTurn:
    return replace(
        turn,
        started_at=normalize_projected_timestamp(turn.started_at, "started_at"),
        ended_at=normalize_projected_timestamp(turn.ended_at, "ended_at"),
    )


def _with_provider_failure_detail(turn: ProjectedTurn) -> ProjectedTurn:
    if turn.failure_reason is not ProjectedTurnFailure.PROVIDER_FAILED:
        return turn
    return replace(
        turn,
        failure_detail=provider_failure_detail(
            turn.result.harness,
            turn.failure_detail,
            source="projection_store",
            provider_status=turn.result.provider_status,
        ),
    )


def _stored_version(turn: ProjectedTurn) -> int:
    return _PUBLISHED if turn.published else _TO_PUBLISH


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
            _stored_version(stored),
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
            _stored_version(stored),
            stored.turn_key,
        ),
    )
    return replace(stored, reply_item_id=reply_item_id)


def _accept_closed(
    conn: Connection, stored: ProjectedTurn, existing: ProjectedTurn
) -> ProjectedTurn:
    comparable_existing = replace(existing, reply_item_id=None, origin=stored.origin)
    comparable_stored = replace(stored, reply_item_id=None)
    if (
        existing.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
        and existing.failure_detail is None
        and stored.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    ):
        # Historical provider_failed rows written before non-empty failure details keep
        # matching when rescanned, without rewriting the immutable closed row.
        comparable_stored = replace(comparable_stored, failure_detail=None)
    if comparable_existing != comparable_stored:
        raise ValueError("A projected turn is immutable")
    if stored.reply_item_id not in (None, existing.reply_item_id):
        raise ValueError("A projected turn's reply item is immutable")
    if existing.origin != stored.origin:
        _ = conn.execute(
            "UPDATE host_projected_turns SET origin = ? WHERE turn_key = ?",
            (stored.origin, stored.turn_key),
        )
    if existing.reply_item_id is None and stored.reply_item_id is not None:
        _ = conn.execute(
            "UPDATE host_projected_turns SET reply_item_id = ? WHERE turn_key = ?",
            (stored.reply_item_id, stored.turn_key),
        )
    return replace(
        existing, origin=stored.origin, reply_item_id=existing.reply_item_id or stored.reply_item_id
    )


def write_projected_turn(
    conn: Connection, turn: ProjectedTurn, *, inbox_ids: Sequence[int] = ()
) -> ProjectedTurn:
    """Record a closed turn, which settles its inputs."""
    _require_transaction(conn, "A projected turn")
    stored = _normalized_turn(turn)
    if stored.origin == "input" and not inbox_ids:
        raise ValueError("An input-origin turn needs at least one inbox input")
    _validate_inputs(conn, stored.turn_key, inbox_ids)
    result = stored.result
    close_open_turn(conn, ProviderTurn(result.session_id, result.provider_turn_id))
    existing = read_projected_turn(conn, stored.turn_key)
    if existing is None:
        stored = _with_provider_failure_detail(stored)
        _insert_turn(conn, stored)
    elif existing.status is ProjectedTurnStatus.INTERRUPTED:
        if not set(read_projected_turn_inputs(conn, stored.turn_key)).issubset(inbox_ids):
            raise ValueError("A closing turn lost previously observed inputs")
        stored = _with_provider_failure_detail(stored)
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
    return stored


def mark_published(conn: Connection, turn: ProjectedTurn) -> ProjectedTurn:
    """Record that nothing is left to do for this turn."""
    _require_transaction(conn, "A projected turn")
    _ = conn.execute(
        "UPDATE host_projected_turns SET projection_version = ? WHERE turn_key = ?",
        (_PUBLISHED, turn.turn_key),
    )
    return replace(turn, published=True)


def unpublished_turns(conn: Connection) -> tuple[ProjectedTurn, ...]:
    """The recorded turns with something left to do, oldest first."""
    rows = conn.execute(
        """
        SELECT turn_key, origin, status, result_json, reply_item_id, failure_reason,
               failure_detail, started_at, ended_at, projection_version
        FROM host_projected_turns WHERE projection_version = ?
        ORDER BY COALESCE(ended_at, started_at), rowid
        """,
        (_TO_PUBLISH,),
    )
    return tuple(_projected_turn(row) for row in object_sequence(rows.fetchall()))


def has_later_turn(conn: Connection, turn: ProjectedTurn) -> bool:
    """Whether a turn that ended after this one is recorded. Of two turns with the same time, or
    without one, the later one was recorded later."""
    found = conn.execute(
        """
        SELECT 1 FROM host_projected_turns AS later, host_projected_turns AS own
        WHERE own.turn_key = ? AND later.turn_key <> own.turn_key AND COALESCE(
            (COALESCE(later.ended_at, later.started_at), later.rowid)
                > (COALESCE(own.ended_at, own.started_at), own.rowid),
            later.rowid > own.rowid
        ) LIMIT 1
        """,
        (turn.turn_key,),
    )
    return object_of(found.fetchone) is not None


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
                origin=origin,
                published=version != _TO_PUBLISH,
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


def latest_turn_start(conn: Connection) -> str | None:
    """When the newest turn known to the record began, closed or in progress."""
    row = object_of(
        conn.execute(
            "SELECT MAX(started_at) FROM (SELECT started_at FROM host_projected_turns "
            "UNION ALL SELECT started_at FROM host_open_turn)"
        ).fetchone
    )
    match row:
        case (None,):
            return None
        case (str() as started_at,):
            return started_at
        case _:
            raise ValueError("Malformed turn start")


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
