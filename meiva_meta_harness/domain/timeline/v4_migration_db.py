"""SQLite snapshot reader, v4 table committer, verifier, and backup helpers."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol, TypeGuard

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemV4
from base.db.sqlite.schema import read_user_version, set_user_version
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.domain.timeline.v4_migration_mapping import parse_json_dict
from meiva_meta_harness.domain.timeline.v4_migration_types import (
    InboxRow,
    MigrationCounts,
    MigrationError,
    PubRow,
    StagedItem,
    parse_harness,
)
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_payload_visibility
from meiva_meta_harness.storage.schemas.timeline_v4 import (
    DROP_HOST_PROJECTED_TURNS_SQL,
    DROP_V3_TIMELINE_TABLES_SQL,
    DROPPED_V3_TIMELINE_TABLES,
    HOST_PROJECTED_TURNS_V4_DDL,
    TIMELINE_V4_TABLES_DDL,
    TIMELINE_V5_VERSION,
)

REQUIRED_V3_TABLES: Final[frozenset[str]] = frozenset(
    {
        "host_inbox",
        "host_inbox_received",
        "agent_publications",
        "agent_timeline_row",
        "host_prior_chat_messages",
        "host_projected_turns",
        "host_projected_turn_inputs",
        "host_projected_work_steps",
        "host_projection_gaps",
        "host_bridge_projection",
        "host_bridge_projection_epoch",
    }
)
_ALLOWED_KINDS: Final[frozenset[str]] = frozenset(k.value for k in TimelineItemKind)


class SqliteOpener(Protocol):
    """Injected factory opening a SQLite connection (supplied by offline CLI or tests)."""

    def __call__(
        self,
        target: str,
        *,
        uri: bool = False,
        isolation_level: Literal["DEFERRED", "IMMEDIATE", "EXCLUSIVE"] | None = "DEFERRED",
    ) -> sqlite3.Connection: ...


@dataclass(frozen=True, slots=True)
class TurnRow:
    turn_key: str
    origin: str
    status: str
    result_json: str
    publication_id: int | None
    failure_reason: str | None
    failure_detail: str | None
    started_at: str | None
    ended_at: str | None
    projection_version: int
    harness: Harness | None
    session_id: str | None
    provider_turn_id: str | None


@dataclass(frozen=True, slots=True)
class WorkStepRow:
    rowid: int
    turn_key: str
    item_id: str
    item_json: str
    ordinal: int | None


@dataclass(frozen=True, slots=True)
class V3Snapshot:
    agent_id: str
    acked_inboxes: frozenset[int]
    delivered_inboxes: frozenset[int]
    old_seen_seq: int
    old_manual_unread: int
    old_max_pub_seq: int
    has_read_state_table: bool
    priors: list[tuple[str, int, str, str, str, str]]
    inbox_rows: dict[int, InboxRow]
    pub_rows: dict[int, PubRow]
    timeline_rows: list[tuple[int, str, int | None, int | None]]
    turns: dict[str, TurnRow]
    turn_by_pub_id: dict[int, str]
    turn_by_inbox: dict[int, str]
    inboxes_by_turn: dict[str, list[int]]
    steps_by_turn: dict[str, list[WorkStepRow]]
    gap_rows: list[tuple[str, str, str | None, str, str, str]]


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _row_tuple(row: object, expected: int) -> tuple[object, ...]:
    if not _is_row_tuple(row):
        raise MigrationError("Malformed SQLite row")
    if len(row) != expected:
        raise MigrationError(f"Expected {expected} SQLite columns, got {len(row)}")
    return row


def fetch_rows(conn: sqlite3.Connection, sql: str, width: int) -> list[tuple[object, ...]]:
    return [_row_tuple(r, width) for r in object_sequence(conn.execute(sql).fetchall())]


def fetch_one(conn: sqlite3.Connection, sql: str, width: int) -> tuple[object, ...] | None:
    raw = object_of(conn.execute(sql).fetchone)
    return None if raw is None else _row_tuple(raw, width)


def as_int(value: object) -> int:
    if type(value) is not int:
        raise MigrationError(f"Expected int column, got {type(value).__name__}")
    return value


def as_opt_int(value: object) -> int | None:
    return None if value is None else as_int(value)


def as_str(value: object) -> str:
    if not isinstance(value, str):
        raise MigrationError(f"Expected str column, got {type(value).__name__}")
    return value


def as_opt_str(value: object) -> str | None:
    return None if value is None else as_str(value)


def as_opt_bytes(value: object) -> bytes | None:
    if value is None or isinstance(value, bytes):
        return value
    raise MigrationError(f"Expected bytes or None column, got {type(value).__name__}")


def table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        as_str(r[0])
        for r in fetch_rows(conn, "SELECT name FROM sqlite_master WHERE type = 'table'", 1)
    }


def backup_sqlite(
    source: Path, target: Path, *, open_db: SqliteOpener, delete_journal: bool = False
) -> None:
    src = open_db(f"file:{source}?mode=ro", uri=True)
    dst = open_db(str(target))
    try:
        src.backup(dst)
        if delete_journal:
            _ = dst.execute("PRAGMA journal_mode = DELETE")
    finally:
        src.close()
        dst.close()


def commit_staged_file(
    staging_path: Path, db_path: Path, *, open_db: SqliteOpener, keep_backup: bool
) -> str | None:
    backup_path: Path | None = None
    if keep_backup:
        candidate = db_path.with_name(f"{db_path.name}.v3.bak")
        if candidate.exists():
            raise MigrationError(f"Backup already exists, refusing to overwrite: {candidate}")
        backup_sqlite(db_path, candidate, open_db=open_db)
        backup_path = candidate
    _ = staging_path.replace(db_path)
    for suffix in ("-wal", "-shm"):
        sidecar = db_path.with_name(f"{db_path.name}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    return None if backup_path is None else str(backup_path)


def _verify_v4_tables_and_version(conn: sqlite3.Connection) -> None:
    raw_version = read_user_version(conn)
    version = -1 if raw_version is None else raw_version
    if version != TIMELINE_V5_VERSION:
        raise MigrationError(f"Expected user_version={TIMELINE_V5_VERSION}, got {version}")
    tables = table_names(conn)
    missing = {"timeline_meta", "timeline_items", "host_projected_turns"} - tables
    if missing:
        raise MigrationError(f"Missing required v4 tables: {sorted(missing)}")
    leftovers = set(DROPPED_V3_TIMELINE_TABLES) & tables
    if leftovers:
        raise MigrationError(f"Legacy v3 tables still present: {sorted(leftovers)}")


def verify_v4_db(
    conn: sqlite3.Connection, *, expected_counts: MigrationCounts | None = None
) -> None:
    _verify_v4_tables_and_version(conn)
    distinct_kinds = {
        as_str(r[0]) for r in fetch_rows(conn, "SELECT DISTINCT kind FROM timeline_items", 1)
    }
    bad_kinds = distinct_kinds - _ALLOWED_KINDS
    if bad_kinds:
        raise MigrationError(f"Unexpected timeline_items kinds: {sorted(bad_kinds)}")
    null_row = fetch_one(
        conn,
        "SELECT COUNT(*) FROM timeline_items WHERE kind = 'system_note' AND note_type IS NULL",
        1,
    )
    if (as_int(null_row[0]) if null_row is not None else -1) != 0:
        raise MigrationError("Found system_note rows with NULL note_type")
    if fk_errors := object_sequence(conn.execute("PRAGMA foreign_key_check").fetchall()):
        raise MigrationError(f"foreign_key_check failed: {fk_errors[:5]}")
    integrity = [as_str(r[0]) for r in fetch_rows(conn, "PRAGMA integrity_check", 1)]
    if integrity != ["ok"]:
        raise MigrationError(f"integrity_check failed: {integrity[:5]}")
    if expected_counts is not None:
        _verify_counts(conn, expected_counts)


def _verify_counts(conn: sqlite3.Connection, counts: MigrationCounts) -> None:
    total_row = fetch_one(conn, "SELECT COUNT(*) FROM timeline_items", 1)
    actual_total = as_int(total_row[0]) if total_row is not None else -1
    if actual_total != counts.total_items:
        raise MigrationError(
            f"timeline_items count mismatch: expected {counts.total_items}, got {actual_total}"
        )
    if counts.prior_out != counts.prior_in:
        raise MigrationError("host_prior_chat_messages count not conserved")
    if counts.inbox_out != counts.inbox_in:
        raise MigrationError("host_inbox count not conserved")
    if counts.publications_out != counts.publications_in:
        raise MigrationError("agent_publications count not conserved")
    if (
        counts.work_steps_out
        + counts.bridge_out
        + counts.dropped_system_prompt
        + counts.deduped_reply_steps
        != counts.work_steps_in + counts.bridge_in
    ):
        raise MigrationError("work_steps / bridge projection count not conserved")
    if counts.gaps_out != counts.gaps_in:
        raise MigrationError("host_projection_gaps count not conserved")


def _load_turns(conn: sqlite3.Connection) -> tuple[dict[str, TurnRow], dict[int, str]]:
    turns: dict[str, TurnRow] = {}
    turn_by_pub_id: dict[int, str] = {}
    for r in fetch_rows(
        conn,
        "SELECT turn_key, origin, status, result_json, publication_id, failure_reason, "
        "failure_detail, started_at, ended_at, projection_version FROM host_projected_turns "
        "ORDER BY rowid",
        10,
    ):
        tkey, result_json = as_str(r[0]), as_str(r[3])
        res = parse_json_dict(result_json, f"host_projected_turns[{tkey}].result_json") or {}
        pub_id = as_opt_int(r[4])
        sess = res.get("session_id")
        pturn = res.get("provider_turn_id")
        turns[tkey] = TurnRow(
            tkey,
            as_str(r[1]),
            as_str(r[2]),
            result_json,
            pub_id,
            as_opt_str(r[5]),
            as_opt_str(r[6]),
            as_opt_str(r[7]),
            as_opt_str(r[8]),
            as_int(r[9]),
            parse_harness(res.get("harness")),
            sess if isinstance(sess, str) else None,
            pturn if isinstance(pturn, str) else None,
        )
        if pub_id is not None:
            turn_by_pub_id[pub_id] = tkey
    return turns, turn_by_pub_id


def _load_work_steps(
    conn: sqlite3.Connection,
    *,
    audit: Callable[[str, dict[str, object]], None],
) -> tuple[dict[str, list[WorkStepRow]], int, int]:
    steps_by_turn: dict[str, list[WorkStepRow]] = {}
    work_steps_in = 0
    null_ordinal_steps = 0
    for r in fetch_rows(
        conn,
        "SELECT rowid, turn_key, item_id, item_json, ordinal FROM host_projected_work_steps "
        "ORDER BY turn_key, COALESCE(ordinal, rowid), rowid",
        5,
    ):
        step = WorkStepRow(as_int(r[0]), as_str(r[1]), as_str(r[2]), as_str(r[3]), as_opt_int(r[4]))
        steps_by_turn.setdefault(step.turn_key, []).append(step)
        work_steps_in += 1
        if step.ordinal is None:
            null_ordinal_steps += 1
            audit("null_ordinal_work_step", {"turn_key": step.turn_key, "item_id": step.item_id})
    return steps_by_turn, work_steps_in, null_ordinal_steps


def _load_delivered_inboxes(conn: sqlite3.Connection, tables: set[str]) -> frozenset[int]:
    if "host_delivery_batch" not in tables:
        return frozenset()
    delivered: set[int] = set()
    for r in fetch_rows(conn, "SELECT input_key, inbox_ids FROM host_delivery_batch", 2):
        key, raw = as_str(r[0]), as_str(r[1])
        try:
            parsed = object_of(json.loads, raw)
        except json.JSONDecodeError as exc:
            raise MigrationError(f"Malformed host_delivery_batch[{key}].inbox_ids: {exc}") from exc
        if not is_object_list(parsed):
            raise MigrationError(f"host_delivery_batch[{key}].inbox_ids must be a list of ints")
        for member in parsed:
            if type(member) is not int or member <= 0:
                raise MigrationError(
                    f"host_delivery_batch[{key}].inbox_ids must contain positive ints"
                )
            delivered.add(member)
    return frozenset(delivered)


def _load_authority_flags(
    conn: sqlite3.Connection, db_path: Path, tables: set[str]
) -> tuple[str, frozenset[int], frozenset[int], int, int, bool]:
    authority_row = (
        fetch_one(conn, "SELECT agent FROM host_authority WHERE singleton = 1", 1)
        if "host_authority" in tables
        else None
    )
    agent_id = as_str(authority_row[0]) if authority_row is not None else db_path.parent.name
    acked_inboxes: frozenset[int] = (
        frozenset(
            as_int(r[0]) for r in fetch_rows(conn, "SELECT inbox_id FROM host_client_inbox_ack", 1)
        )
        if "host_client_inbox_ack" in tables
        else frozenset()
    )
    has_read_state = "publication_read_state" in tables
    rs_row = (
        fetch_one(
            conn,
            "SELECT seen_seq, manual_unread FROM publication_read_state WHERE singleton = 1",
            2,
        )
        if has_read_state
        else None
    )
    delivered_inboxes = _load_delivered_inboxes(conn, tables)
    return (
        agent_id,
        acked_inboxes,
        delivered_inboxes,
        as_int(rs_row[0]) if rs_row is not None else 0,
        as_int(rs_row[1]) if rs_row is not None else 0,
        has_read_state,
    )


def _load_inbox_and_pubs(
    conn: sqlite3.Connection,
) -> tuple[dict[int, InboxRow], dict[int, PubRow]]:
    inbox_rows = {
        as_int(r[0]): InboxRow(
            as_int(r[0]),
            as_str(r[1]),
            as_str(r[2]),
            as_str(r[3]),
            as_str(r[4]),
            as_opt_str(r[5]),
            as_str(r[6]),
            as_opt_str(r[7]),
        )
        for r in fetch_rows(
            conn,
            "SELECT i.id, i.inbox_operation_id, i.principal, i.kind, i.content, i.payload_json, "
            "i.delivery, r.received_at FROM host_inbox AS i "
            "LEFT JOIN host_inbox_received AS r ON r.inbox_id = i.id ORDER BY i.id",
            8,
        )
    }
    pub_rows = {
        as_int(r[0]): PubRow(
            as_int(r[0]),
            as_str(r[1]),
            as_opt_bytes(r[2]),
            as_str(r[3]),
            as_opt_str(r[4]),
            as_str(r[5]),
            as_str(r[6]),
        )
        for r in fetch_rows(
            conn,
            "SELECT id, source_key, runtime_source_key, mode, content, suggestions, created_at "
            "FROM agent_publications ORDER BY id",
            7,
        )
    }
    return inbox_rows, pub_rows


def load_v3_snapshot(
    conn: sqlite3.Connection,
    db_path: Path,
    *,
    audit: Callable[[str, dict[str, object]], None],
) -> tuple[V3Snapshot, MigrationCounts]:
    tables = table_names(conn)
    missing = REQUIRED_V3_TABLES - tables
    if missing:
        raise MigrationError(f"Missing required v3 tables: {sorted(missing)}")
    quick = [as_str(r[0]) for r in fetch_rows(conn, "PRAGMA quick_check", 1)]
    if quick != ["ok"]:
        raise MigrationError(f"Source quick_check failed: {quick[:5]}")
    agent_id, acked_inboxes, delivered_inboxes, old_seen_seq, old_manual_unread, has_rs = (
        _load_authority_flags(conn, db_path, tables)
    )
    priors = [
        (as_str(r[0]), as_int(r[1]), as_str(r[2]), as_str(r[3]), as_str(r[4]), as_str(r[5]))
        for r in fetch_rows(
            conn,
            "SELECT agent, position, id, role, content, created_at "
            "FROM host_prior_chat_messages ORDER BY agent, position",
            6,
        )
    ]
    inbox_rows, pub_rows = _load_inbox_and_pubs(conn)
    timeline_rows = [
        (as_int(r[0]), as_str(r[1]), as_opt_int(r[2]), as_opt_int(r[3]))
        for r in fetch_rows(
            conn,
            "SELECT seq, kind, inbox_id, publication_id FROM agent_timeline_row ORDER BY seq",
            4,
        )
    ]
    turns, turn_by_pub_id = _load_turns(conn)
    turn_by_inbox: dict[int, str] = {}
    inboxes_by_turn: dict[str, list[int]] = {}
    for r in fetch_rows(
        conn,
        "SELECT inbox_id, turn_key FROM host_projected_turn_inputs ORDER BY turn_key, ordinal",
        2,
    ):
        iid, tkey = as_int(r[0]), as_str(r[1])
        turn_by_inbox[iid] = tkey
        inboxes_by_turn.setdefault(tkey, []).append(iid)
    steps_by_turn, work_steps_in, null_ordinal_steps = _load_work_steps(conn, audit=audit)
    gap_rows = [
        (as_str(r[0]), as_str(r[1]), as_opt_str(r[2]), as_str(r[3]), as_str(r[4]), as_str(r[5]))
        for r in fetch_rows(
            conn,
            "SELECT gap_key, harness, session_id, source_ref, detail, observed_at "
            "FROM host_projection_gaps ORDER BY observed_at, gap_key",
            6,
        )
    ]
    counts = MigrationCounts(
        prior_in=len(priors),
        inbox_in=len(inbox_rows),
        publications_in=len(pub_rows),
        work_steps_in=work_steps_in,
        null_ordinal_steps=null_ordinal_steps,
        gaps_in=len(gap_rows),
    )
    old_max_pub_row = fetch_one(
        conn,
        "SELECT COALESCE(MAX(seq), 0) FROM agent_timeline_row WHERE publication_id IS NOT NULL",
        1,
    )
    old_max_pub_seq = as_int(old_max_pub_row[0]) if old_max_pub_row is not None else 0
    snap = V3Snapshot(
        agent_id=agent_id,
        acked_inboxes=acked_inboxes,
        delivered_inboxes=delivered_inboxes,
        old_seen_seq=old_seen_seq,
        old_manual_unread=old_manual_unread,
        old_max_pub_seq=old_max_pub_seq,
        has_read_state_table=has_rs,
        priors=priors,
        inbox_rows=inbox_rows,
        pub_rows=pub_rows,
        timeline_rows=timeline_rows,
        turns=turns,
        turn_by_pub_id=turn_by_pub_id,
        turn_by_inbox=turn_by_inbox,
        inboxes_by_turn=inboxes_by_turn,
        steps_by_turn=steps_by_turn,
        gap_rows=gap_rows,
    )
    return snap, counts


def _build_insert_row(idx: int, item: StagedItem) -> tuple[object, ...]:
    validated = TimelineItemV4(
        seq=str(idx),
        rev=str(idx),
        item_id=item.item_id,
        turn_id=item.turn_id,
        parent_item_id=item.parent_item_id,
        kind=item.kind,
        status=item.status,
        note_type=item.note_type,
        note_harness=item.note_harness,
        source=item.source,
        show_timestamp=item.show_timestamp,
        payload=item.payload,
        body_state=item.body_state,
        created_at=item.created_at,
        started_at=item.started_at,
        ended_at=item.ended_at,
        inbox_id=item.inbox_id,
        meta=item.meta,
    )
    return (
        idx,
        idx,
        validated.item_id,
        validated.turn_id,
        validated.parent_item_id,
        validated.kind.value,
        validated.status.value,
        validated.note_type,
        None if validated.note_harness is None else validated.note_harness.value,
        validated.source,
        int(validated.show_timestamp),
        validated.payload,
        validated.body_state.value,
        validated.created_at,
        validated.started_at,
        validated.ended_at,
        validated.inbox_id,
        item.source_key,
        validated.meta.model_dump_json(),
    )


def _remap_seen_seq(
    conn: sqlite3.Connection,
    *,
    old_seen_seq: int,
    old_max_pub_seq: int,
    old_manual_unread: int,
    has_read_state_table: bool,
    old_to_new_seq: dict[int, int],
    staged: list[StagedItem],
) -> None:
    if not has_read_state_table or old_manual_unread != 0:
        return
    if old_seen_seq >= old_max_pub_seq:
        # v3 had no unread publications: advance seen_seq past migrated priors and
        # unexpanded historical agent_chat items appended after old timeline rows.
        new_seen_seq = max(
            (
                idx
                for idx, item in enumerate(staged, start=1)
                if item.kind is TimelineItemKind.ASSISTANT_MESSAGE
                and evaluate_assistant_payload_visibility(
                    item.payload,
                    reply_mode=item.meta.reply_mode,
                    non_human_wake=bool(item.meta.non_human_wake),
                    explicit_visibility=bool(item.meta.explicit_visibility),
                    source=item.source,
                ).user_facing
            ),
            default=0,
        )
    elif old_seen_seq > 0:
        earlier = [k for k in old_to_new_seq if k <= old_seen_seq]
        new_seen_seq = old_to_new_seq.get(
            old_seen_seq, old_to_new_seq[max(earlier)] if earlier else 0
        )
    else:
        return
    if new_seen_seq <= 0:
        return
    _ = conn.execute(
        "INSERT INTO publication_read_state (singleton, seen_seq) VALUES (1, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET seen_seq = excluded.seen_seq "
        "WHERE publication_read_state.seen_seq < excluded.seen_seq",
        (new_seen_seq,),
    )


def _rebuild_turns(
    conn: sqlite3.Connection, turns: dict[str, TurnRow], pub_item_id_by_pub_id: dict[int, str]
) -> None:
    _ = conn.execute(DROP_HOST_PROJECTED_TURNS_SQL)
    _ = conn.execute(HOST_PROJECTED_TURNS_V4_DDL)
    _ = conn.executemany(
        """
        INSERT INTO host_projected_turns (
            turn_key, origin, status, result_json, reply_item_id,
            failure_reason, failure_detail, started_at, ended_at, projection_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                t.turn_key,
                t.origin,
                t.status,
                t.result_json,
                pub_item_id_by_pub_id.get(t.publication_id)
                if t.status == "completed" and t.publication_id is not None
                else None,
                t.failure_reason,
                t.failure_detail,
                t.started_at,
                t.ended_at,
                t.projection_version,
            )
            for t in turns.values()
        ],
    )


def commit_v4_tables(
    conn: sqlite3.Connection,
    staged: list[StagedItem],
    turns: dict[str, TurnRow],
    pub_item_id_by_pub_id: dict[int, str],
    old_seen_seq: int,
    counts: MigrationCounts,
    *,
    old_max_pub_seq: int = 0,
    old_manual_unread: int = 0,
    has_read_state_table: bool = True,
) -> None:
    if len(staged) != counts.total_items:
        raise MigrationError("Staged count mismatch before commit")
    _ = conn.execute("PRAGMA foreign_keys = OFF")
    try:
        _ = conn.execute("BEGIN")
        _ = conn.executescript(TIMELINE_V4_TABLES_DDL)
        old_to_new_seq = {
            item.old_timeline_seq: idx
            for idx, item in enumerate(staged, start=1)
            if item.old_timeline_seq is not None
        }
        insert_rows = [_build_insert_row(idx, item) for idx, item in enumerate(staged, start=1)]
        _ = conn.executemany(
            """
            INSERT INTO timeline_items (
                seq, rev, item_id, turn_id, parent_item_id, kind, status,
                note_type, note_harness, source, show_timestamp,
                payload, body_state, created_at, started_at, ended_at,
                inbox_id, source_key, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            insert_rows,
        )
        _ = conn.execute("INSERT INTO timeline_meta (singleton, rev) VALUES (1, ?)", (len(staged),))
        _remap_seen_seq(
            conn,
            old_seen_seq=old_seen_seq,
            old_max_pub_seq=old_max_pub_seq,
            old_manual_unread=old_manual_unread,
            has_read_state_table=has_read_state_table,
            old_to_new_seq=old_to_new_seq,
            staged=staged,
        )
        _rebuild_turns(conn, turns, pub_item_id_by_pub_id)
        for drop_sql in DROP_V3_TIMELINE_TABLES_SQL:
            _ = conn.execute(drop_sql)
        set_user_version(conn, TIMELINE_V5_VERSION)
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        _ = conn.execute("PRAGMA foreign_keys = ON")
