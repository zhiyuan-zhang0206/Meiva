"""Orchestration for fail-closed offline Timeline v3 -> v4 `agent.db` migration."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.db.sqlite.schema import read_user_version, set_user_version
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.domain.timeline.v4_migration_db import (
    SqliteOpener,
    V3Snapshot,
    WorkStepRow,
    as_int,
    as_str,
    backup_sqlite,
    commit_staged_file,
    commit_v4_tables,
    fetch_rows,
    load_v3_snapshot,
    verify_v4_db,
)
from meiva_meta_harness.domain.timeline.v4_migration_mapping import (
    TURN_STATUSES,
    ToolPairingState,
    build_item_meta,
    classify_inbox,
    convert_projected_item,
    parse_json_dict,
    rewrite_quote_references,
)
from meiva_meta_harness.domain.timeline.v4_migration_types import (
    MAX_ITEM_ID_LEN,
    MAX_TURN_ID_LEN,
    AuditEvent,
    InboxRow,
    MigrationCounts,
    MigrationError,
    MigrationResult,
    ProjectedItemContext,
    PubRow,
    RecordResolver,
    StagedItem,
    bounded_id,
    norm_utc,
    parse_harness,
    parse_suggestions,
)
from meiva_meta_harness.storage.schemas.timeline_v4 import (
    TIMELINE_V4_VERSION,
    TIMELINE_V5_VERSION,
    upgrade_timeline_v4_to_v5,
)

_REPLY_MODES: Final[frozenset[str]] = frozenset({"naive", "prefix"})
_PROJECTED_REPLY_PREFIX: Final[str] = "meiva.projected-turn-reply.v1:"
_REPLY_STEP_KINDS: Final[frozenset[str]] = frozenset({"agent_chat", "assistant_message"})


@dataclass(frozen=True, slots=True)
class _ResolvedPubStep:
    turn_key: str
    step: WorkStepRow
    raw_item: dict[str, object]
    payload: str


@dataclass(slots=True)
class _BuildContext:
    snapshot: V3Snapshot
    record_resolver: RecordResolver | None
    audit: Callable[[str, dict[str, object]], None]
    counts: MigrationCounts
    legacy_ref_map: dict[str, str] = field(default_factory=dict)
    pub_item_id_by_pub_id: dict[int, str] = field(default_factory=dict)
    resolved_pub_steps: dict[int, _ResolvedPubStep] = field(default_factory=dict)
    absorbed_step_keys: dict[tuple[str, str], str] = field(default_factory=dict)
    expanded_turns: set[str] = field(default_factory=set)
    seen_inboxes: set[int] = field(default_factory=set)
    seen_pubs: set[int] = field(default_factory=set)


def _index_projected_reply_steps(ctx: _BuildContext) -> None:
    snap = ctx.snapshot
    for row in snap.pub_rows.values():
        if row.content is not None or not row.source_key.startswith(_PROJECTED_REPLY_PREFIX):
            continue
        turn_key = snap.turn_by_pub_id.get(row.pub_id) or row.source_key.removeprefix(
            _PROJECTED_REPLY_PREFIX
        )
        if ctx.record_resolver is not None:
            resolved = ctx.record_resolver(
                source_key=row.source_key,
                runtime_source_key=row.runtime_source_key,
                turn_key=snap.turn_by_pub_id.get(row.pub_id),
            )
            if resolved is not None:
                continue
        steps = snap.steps_by_turn.get(turn_key, ())
        matched: _ResolvedPubStep | None = None
        for step in steps:
            if (turn_key, step.item_id) in ctx.absorbed_step_keys:
                continue
            raw_item = parse_json_dict(step.item_json, f"work_step[{turn_key}:{step.item_id}]")
            if raw_item is None:
                continue
            raw_kind = raw_item.get("kind")
            raw_payload = raw_item.get("payload")
            if (
                isinstance(raw_kind, str)
                and raw_kind in _REPLY_STEP_KINDS
                and isinstance(raw_payload, str)
            ):
                matched = _ResolvedPubStep(turn_key, step, raw_item, raw_payload)
        if matched is None:
            continue
        item_id = bounded_id("pub", f"pub:{row.source_key}", MAX_ITEM_ID_LEN)
        ctx.resolved_pub_steps[row.pub_id] = matched
        ctx.absorbed_step_keys[(turn_key, matched.step.item_id)] = item_id


def build_records_resolver(records_json: Path | None) -> RecordResolver | None:
    if records_json is None:
        return None
    raw = object_of(json.loads, records_json.read_text(encoding="utf-8"))
    if not is_object_dict(raw):
        raise MigrationError("--records-json must map string keys to string reply bodies")
    mapping: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(value, str):
            raise MigrationError("--records-json must map string keys to string reply bodies")
        mapping[key] = value

    def resolve(
        *,
        source_key: str,
        runtime_source_key: bytes | None,
        turn_key: str | None,
    ) -> str | None:
        if source_key in mapping:
            return mapping[source_key]
        if runtime_source_key is not None and runtime_source_key.hex() in mapping:
            return mapping[runtime_source_key.hex()]
        if turn_key is not None and turn_key in mapping:
            return mapping[turn_key]
        return None

    return resolve


def _emit_turn_steps(ctx: _BuildContext, turn_key: str, target: list[StagedItem]) -> None:
    if turn_key in ctx.expanded_turns:
        return
    ctx.expanded_turns.add(turn_key)
    snap = ctx.snapshot
    turn = snap.turns.get(turn_key)
    turn_status = TURN_STATUSES[turn.status] if turn is not None else TimelineItemStatus.COMPLETED
    safe_turn_id = bounded_id("turn", turn_key, MAX_TURN_ID_LEN)
    pairing = ToolPairingState()
    for step in snap.steps_by_turn.get(turn_key, ()):
        absorbed_pub_id = ctx.absorbed_step_keys.get((turn_key, step.item_id))
        if absorbed_pub_id is not None:
            for turn_inbox in snap.inboxes_by_turn.get(turn_key, ()):
                ctx.legacy_ref_map[
                    f"host-live:{snap.agent_id}:0:{turn_inbox}:work:{step.item_id}"
                ] = absorbed_pub_id
            ctx.counts = replace(ctx.counts, deduped_reply_steps=ctx.counts.deduped_reply_steps + 1)
            continue
        raw_item = parse_json_dict(step.item_json, f"work_step[{turn_key}:{step.item_id}]")
        if raw_item is None:
            raise MigrationError(f"Empty item_json for work step {turn_key}:{step.item_id}")
        new_id = bounded_id("work", f"work:{turn_key}:{step.item_id}", MAX_ITEM_ID_LEN)
        for turn_inbox in snap.inboxes_by_turn.get(turn_key, ()):
            ctx.legacy_ref_map[f"host-live:{snap.agent_id}:0:{turn_inbox}:work:{step.item_id}"] = (
                new_id
            )
        item_ctx = ProjectedItemContext(
            item_id=new_id,
            turn_id=safe_turn_id,
            status=turn_status,
            turn_harness=None if turn is None else turn.harness,
            session_id=None if turn is None else turn.session_id,
            provider_turn_id=None if turn is None else turn.provider_turn_id,
            legacy_ref=step.item_id,
        )
        converted, pairing, events, is_orphan = convert_projected_item(raw_item, item_ctx, pairing)
        for event_name, detail in events:
            ctx.audit(event_name, detail)
        if is_orphan:
            ctx.counts = replace(ctx.counts, orphan_tool_outputs=ctx.counts.orphan_tool_outputs + 1)
        if converted is None:
            ctx.counts = replace(
                ctx.counts, dropped_system_prompt=ctx.counts.dropped_system_prompt + 1
            )
        else:
            target.append(converted)
            ctx.counts = replace(ctx.counts, work_steps_out=ctx.counts.work_steps_out + 1)


def _emit_inbox(
    ctx: _BuildContext, row: InboxRow, old_seq: int | None, target: list[StagedItem]
) -> None:
    if row.inbox_id in ctx.seen_inboxes:
        return
    ctx.seen_inboxes.add(row.inbox_id)
    snap = ctx.snapshot
    kind, note_type, note_harness, source = classify_inbox(row)
    turn_key = snap.turn_by_inbox.get(row.inbox_id)
    turn = snap.turns.get(turn_key) if turn_key is not None else None
    if turn is not None:
        status = TURN_STATUSES[turn.status]
    elif (
        row.inbox_id in snap.acked_inboxes
        or row.inbox_id in snap.delivered_inboxes
        or (kind is TimelineItemKind.SYSTEM_NOTE and note_type != "peer_message")
    ):
        status = TimelineItemStatus.COMPLETED
    else:
        status = TimelineItemStatus.PENDING
    created_at = norm_utc(row.received_at)
    if created_at is None:
        ctx.counts = replace(ctx.counts, missing_received_at=ctx.counts.missing_received_at + 1)
        ctx.audit("missing_received_at", {"inbox_id": row.inbox_id})
    payload_dict = (
        parse_json_dict(row.payload_json, f"host_inbox[{row.inbox_id}].payload_json") or {}
    )
    extra: dict[str, object] = {
        "delivery": InboxDelivery(row.delivery),
        "legacy_ref": f"inbox:{row.inbox_id}",
    }
    if note_type == "question_answer":
        extra["input_origin"] = "system"
    elif kind is TimelineItemKind.SYSTEM_NOTE:
        extra["input_origin"] = source
    item_id = f"inbox:{row.inbox_id}"
    ctx.legacy_ref_map[f"host-live:{snap.agent_id}:0:{row.inbox_id}:0"] = item_id
    target.append(
        StagedItem(
            item_id=item_id,
            turn_id=None if turn_key is None else bounded_id("turn", turn_key, MAX_TURN_ID_LEN),
            kind=kind,
            status=status,
            note_type=note_type,
            note_harness=note_harness,
            source=source,
            show_timestamp=created_at is not None,
            payload=row.content,
            created_at=created_at,
            inbox_id=row.inbox_id,
            meta=build_item_meta(payload_dict, extra=extra),
            old_timeline_seq=old_seq,
        )
    )
    ctx.counts = replace(ctx.counts, inbox_out=ctx.counts.inbox_out + 1)
    if turn_key is not None:
        _emit_turn_steps(ctx, turn_key, target)


def _resolve_pub_body(
    ctx: _BuildContext,
    row: PubRow,
    turn_key: str | None,
    meta_fields: dict[str, object],
) -> tuple[str, TimelineBodyState, TimelineItemStatus]:
    if row.content is not None:
        return row.content, TimelineBodyState.AVAILABLE, TimelineItemStatus.COMPLETED
    resolved = (
        None
        if ctx.record_resolver is None
        else ctx.record_resolver(
            source_key=row.source_key,
            runtime_source_key=row.runtime_source_key,
            turn_key=turn_key,
        )
    )
    if resolved is not None:
        return resolved, TimelineBodyState.AVAILABLE, TimelineItemStatus.COMPLETED
    meta_fields["failure_reason"] = "record_unavailable"
    meta_fields["failure_detail"] = (
        "Historical publication content was not stored inline and no CLI record body was resolved"
    )
    ctx.counts = replace(
        ctx.counts, unavailable_publications=ctx.counts.unavailable_publications + 1
    )
    ctx.audit(
        "unavailable_publication",
        {"publication_id": row.pub_id, "source_key": row.source_key, "turn_key": turn_key},
    )
    return "", TimelineBodyState.UNAVAILABLE, TimelineItemStatus.FAILED


def _emit_publication(
    ctx: _BuildContext, row: PubRow, old_seq: int | None, target: list[StagedItem]
) -> None:
    if row.pub_id in ctx.seen_pubs:
        return
    ctx.seen_pubs.add(row.pub_id)
    if row.mode not in _REPLY_MODES:
        raise MigrationError(f"Invalid publication mode {row.mode!r} on id={row.pub_id}")
    snap = ctx.snapshot
    item_id = bounded_id("pub", f"pub:{row.source_key}", MAX_ITEM_ID_LEN)
    ctx.pub_item_id_by_pub_id[row.pub_id] = item_id
    ctx.legacy_ref_map[f"host-attached:{snap.agent_id}:publication:{row.source_key}:1"] = item_id
    ctx.legacy_ref_map[f"host-attached:{snap.agent_id}:publication:{row.pub_id}:1"] = item_id
    ctx.legacy_ref_map[row.source_key] = item_id
    ctx.legacy_ref_map[str(row.pub_id)] = item_id
    turn_key = snap.turn_by_pub_id.get(row.pub_id)
    resolved_step = ctx.resolved_pub_steps.get(row.pub_id)
    if resolved_step is not None and turn_key is None:
        turn_key = resolved_step.turn_key
    suggestions = parse_suggestions(row.suggestions_json, row.pub_id)
    # Historical v3 publications already had visibility prefixes stripped on write;
    # store `reply_mode = "naive"` so read-time evaluation keeps them visible verbatim.
    meta_fields: dict[str, object] = {"reply_mode": "naive", "legacy_ref": f"pub:{row.pub_id}"}
    if suggestions is not None:
        meta_fields["suggestions"] = suggestions
    if resolved_step is not None:
        turn = snap.turns.get(resolved_step.turn_key)
        if turn is not None:
            if turn.harness is not None:
                meta_fields["harness"] = turn.harness
            if turn.session_id is not None:
                meta_fields["session_id"] = turn.session_id
            if turn.provider_turn_id is not None:
                meta_fields["provider_turn_id"] = turn.provider_turn_id
        payload = resolved_step.payload
        body_state = TimelineBodyState.AVAILABLE
        status = TimelineItemStatus.COMPLETED
        meta = build_item_meta(resolved_step.raw_item, extra=meta_fields)
    else:
        payload, body_state, status = _resolve_pub_body(ctx, row, turn_key, meta_fields)
        meta = TimelineItemMeta.model_validate(meta_fields)
    target.append(
        StagedItem(
            item_id=item_id,
            turn_id=None if turn_key is None else bounded_id("turn", turn_key, MAX_TURN_ID_LEN),
            kind=TimelineItemKind.ASSISTANT_MESSAGE,
            status=status,
            payload=payload,
            body_state=body_state,
            created_at=norm_utc(row.created_at),
            source_key=row.source_key,
            meta=meta,
            old_timeline_seq=old_seq,
        )
    )
    ctx.counts = replace(ctx.counts, publications_out=ctx.counts.publications_out + 1)


def _merge_chronologically(
    primary: list[StagedItem],
    secondary: list[StagedItem],
) -> list[StagedItem]:
    if not secondary:
        return primary
    merged: list[tuple[str, int, int, StagedItem]] = []
    for source_rank, items in ((0, primary), (1, secondary)):
        last_ts = ""
        for idx, item in enumerate(items):
            last_ts = item.created_at or item.started_at or item.ended_at or last_ts
            merged.append((last_ts, source_rank, idx, item))
    merged.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    return [entry[3] for entry in merged]


def _merge_bridge_items(
    conn: sqlite3.Connection,
    timeline_staged: list[StagedItem],
    ctx: _BuildContext,
) -> list[StagedItem]:
    bridge_rows = fetch_rows(
        conn,
        "SELECT binding_id, generation, provider_turn_id, provider_item_id, position, payload "
        "FROM host_bridge_projection ORDER BY binding_id, generation, position",
        6,
    )
    ctx.counts = replace(ctx.counts, bridge_in=len(bridge_rows))
    if not bridge_rows:
        return timeline_staged
    bridge_staged: list[StagedItem] = []
    pairings: dict[tuple[str, int, str], ToolPairingState] = {}
    for row in bridge_rows:
        binding_id, gen = as_str(row[0]), as_int(row[1])
        pturn_id, pitem_id, payload_json = as_str(row[2]), as_str(row[3]), as_str(row[5])
        envelope = parse_json_dict(
            payload_json, f"host_bridge_projection[{binding_id}:{pturn_id}:{pitem_id}]"
        )
        raw_item = None if envelope is None else envelope.get("item")
        if not is_object_dict(raw_item):
            raise MigrationError(f"Malformed bridge projection payload for {pitem_id}")
        scope = (binding_id, gen, pturn_id)
        item_ctx = ProjectedItemContext(
            item_id=bounded_id(
                "br", f"br:{binding_id}:{gen}:{pturn_id}:{pitem_id}", MAX_ITEM_ID_LEN
            ),
            turn_id=bounded_id("turn", f"br:{binding_id}:{gen}:{pturn_id}", MAX_TURN_ID_LEN),
            status=TimelineItemStatus.COMPLETED,
            turn_harness=None,
            session_id=None,
            provider_turn_id=pturn_id,
            legacy_ref=f"bridge:{binding_id}:{gen}:{pturn_id}:{pitem_id}",
        )
        converted, next_pairing, events, is_orphan = convert_projected_item(
            raw_item, item_ctx, pairings.get(scope, ToolPairingState())
        )
        pairings[scope] = next_pairing
        for event_name, detail in events:
            ctx.audit(event_name, detail)
        if is_orphan:
            ctx.counts = replace(ctx.counts, orphan_tool_outputs=ctx.counts.orphan_tool_outputs + 1)
        if converted is None:
            ctx.counts = replace(
                ctx.counts, dropped_system_prompt=ctx.counts.dropped_system_prompt + 1
            )
        else:
            bridge_staged.append(converted)
            ctx.counts = replace(ctx.counts, bridge_out=ctx.counts.bridge_out + 1)
    return _merge_chronologically(timeline_staged, bridge_staged)


def _emit_priors(ctx: _BuildContext, target: list[StagedItem]) -> None:
    for p_agent, _pos, p_id, role, content, created_at in ctx.snapshot.priors:
        item_id = bounded_id("prior", f"prior:{p_id}", MAX_ITEM_ID_LEN)
        legacy_ref = f"host-prior:{p_agent}:{p_id}"
        ctx.legacy_ref_map[legacy_ref] = item_id
        kind = (
            TimelineItemKind.USER_MESSAGE if role == "user" else TimelineItemKind.ASSISTANT_MESSAGE
        )
        meta = (
            TimelineItemMeta(legacy_ref=legacy_ref, reply_mode="naive")
            if kind is TimelineItemKind.ASSISTANT_MESSAGE
            else TimelineItemMeta(legacy_ref=legacy_ref)
        )
        target.append(
            StagedItem(
                item_id=item_id,
                kind=kind,
                status=TimelineItemStatus.COMPLETED,
                payload=content,
                created_at=norm_utc(created_at),
                meta=meta,
            )
        )
        ctx.counts = replace(ctx.counts, prior_out=ctx.counts.prior_out + 1)


def _emit_timeline_rows(ctx: _BuildContext) -> list[StagedItem]:
    snap = ctx.snapshot
    target: list[StagedItem] = []
    for old_seq, row_kind, inbox_id, pub_id in snap.timeline_rows:
        if row_kind == "inbox" and inbox_id is not None:
            _emit_inbox(ctx, snap.inbox_rows[inbox_id], old_seq, target)
        elif row_kind in ("publication", "reply") and pub_id is not None:
            _emit_publication(ctx, snap.pub_rows[pub_id], old_seq, target)
        else:
            raise MigrationError(f"Unknown or incomplete agent_timeline_row.kind={row_kind!r}")
    return target


def _stamp_turn_fallback(items: list[StagedItem], turn_ts: str | None) -> list[StagedItem]:
    if turn_ts is None:
        return items
    return [
        item
        if (item.created_at or item.started_at or item.ended_at)
        else replace(item, created_at=turn_ts)
        for item in items
    ]


def _emit_unexpanded_turns(ctx: _BuildContext) -> list[StagedItem]:
    snap = ctx.snapshot
    unexpanded = sorted(
        (tkey for tkey in snap.steps_by_turn if tkey not in ctx.expanded_turns),
        key=lambda tkey: (
            (snap.turns[tkey].started_at or snap.turns[tkey].ended_at or "")
            if tkey in snap.turns
            else "",
            tkey,
        ),
    )
    out: list[StagedItem] = []
    for tkey in unexpanded:
        turn_items: list[StagedItem] = []
        _emit_turn_steps(ctx, tkey, turn_items)
        turn = snap.turns.get(tkey)
        turn_ts = norm_utc(turn.started_at or turn.ended_at) if turn is not None else None
        out.extend(_stamp_turn_fallback(turn_items, turn_ts))
    return out


def _emit_gap_items(ctx: _BuildContext) -> list[StagedItem]:
    out: list[StagedItem] = []
    for gap_key, harness, session_id, source_ref, detail, observed_at in ctx.snapshot.gap_rows:
        out.append(
            StagedItem(
                item_id=bounded_id("gap", f"gap:{gap_key}", MAX_ITEM_ID_LEN),
                kind=TimelineItemKind.SYSTEM_NOTE,
                status=TimelineItemStatus.FAILED,
                note_type="platform_notice",
                source="projection_gap",
                payload=detail,
                created_at=norm_utc(observed_at),
                meta=TimelineItemMeta(
                    gap_key=gap_key,
                    source_ref=source_ref,
                    harness=parse_harness(harness),
                    session_id=session_id,
                    failure_reason="projection_gap",
                ),
            )
        )
        ctx.counts = replace(ctx.counts, gaps_out=ctx.counts.gaps_out + 1)
    return out


def _emit_orphans_and_gaps(ctx: _BuildContext, target: list[StagedItem]) -> list[StagedItem]:
    snap = ctx.snapshot
    for row in snap.inbox_rows.values():
        _emit_inbox(ctx, row, None, target)
    for pub in snap.pub_rows.values():
        _emit_publication(ctx, pub, None, target)
    chronological_orphans = _emit_unexpanded_turns(ctx) + _emit_gap_items(ctx)
    return _merge_chronologically(target, chronological_orphans)


def _register_reply_quotes(ctx: _BuildContext) -> None:
    snap = ctx.snapshot
    for turn_key, turn in snap.turns.items():
        if turn.publication_id is not None and turn.publication_id in ctx.pub_item_id_by_pub_id:
            reply_id = ctx.pub_item_id_by_pub_id[turn.publication_id]
            for turn_inbox in snap.inboxes_by_turn.get(turn_key, ()):
                ctx.legacy_ref_map[f"host-live:{snap.agent_id}:0:{turn_inbox}:1"] = reply_id


def _stage_migration(
    conn: sqlite3.Connection,
    db_path: Path,
    *,
    record_resolver: RecordResolver | None,
    audit: Callable[[str, dict[str, object]], None],
) -> MigrationCounts:
    snap, counts = load_v3_snapshot(conn, db_path, audit=audit)
    ctx = _BuildContext(snap, record_resolver, audit, counts)
    _index_projected_reply_steps(ctx)
    staged: list[StagedItem] = []
    _emit_priors(ctx, staged)
    staged.extend(_merge_bridge_items(conn, _emit_timeline_rows(ctx), ctx))
    staged = _emit_orphans_and_gaps(ctx, staged)
    _register_reply_quotes(ctx)
    rewritten_items, final_counts, quote_events = rewrite_quote_references(
        tuple(staged), ctx.legacy_ref_map, ctx.counts
    )
    for event_name, detail in quote_events:
        audit(event_name, detail)
    final_counts = replace(final_counts, total_items=len(rewritten_items))
    commit_v4_tables(
        conn,
        list(rewritten_items),
        snap.turns,
        ctx.pub_item_id_by_pub_id,
        snap.old_seen_seq,
        final_counts,
        old_max_pub_seq=snap.old_max_pub_seq,
        old_manual_unread=snap.old_manual_unread,
        has_read_state_table=snap.has_read_state_table,
    )
    _ = conn.execute("VACUUM")
    verify_v4_db(conn, expected_counts=final_counts)
    return final_counts


def migrate_agent_db(
    db_path: Path,
    *,
    open_db: SqliteOpener,
    apply: bool = False,
    skip_already_v4: bool = False,
    keep_backup: bool = True,
    record_resolver: RecordResolver | None = None,
) -> MigrationResult:
    """Migrate one v3 `agent.db` via an isolated SQLite backup copy (fail-closed)."""
    if not db_path.is_file():
        raise MigrationError(f"Database file does not exist: {db_path}")
    events: list[AuditEvent] = []

    def audit(event: str, detail: dict[str, object]) -> None:
        events.append(AuditEvent(event=event, db_path=str(db_path), detail=detail))

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{db_path.name}.v4.",
        suffix=".tmp",
        dir=str(db_path.parent) if apply else None,
    )
    os.close(fd)
    staging_path = Path(tmp_name)
    try:
        backup_sqlite(db_path, staging_path, open_db=open_db, delete_journal=True)
        conn = open_db(str(staging_path), isolation_level=None)
        try:
            raw_version = read_user_version(conn)
            version = -1 if raw_version is None else raw_version
            if version == TIMELINE_V5_VERSION and skip_already_v4:
                verify_v4_db(conn)
                return MigrationResult(
                    str(db_path), "already_v4", MigrationCounts(), audit_events=tuple(events)
                )
            if version == TIMELINE_V4_VERSION:
                conn.execute("BEGIN")
                try:
                    upgrade_timeline_v4_to_v5(conn)
                    set_user_version(conn, TIMELINE_V5_VERSION)
                    conn.commit()
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
                verify_v4_db(conn)
                counts = MigrationCounts()
            elif version != 3:
                raise MigrationError(f"Expected user_version=3 or 4 for {db_path}, got {version}")
            else:
                counts = _stage_migration(
                    conn, db_path, record_resolver=record_resolver, audit=audit
                )
        finally:
            conn.close()
        if not apply:
            return MigrationResult(str(db_path), "dry_run_ok", counts, audit_events=tuple(events))
        backup_str = commit_staged_file(
            staging_path, db_path, open_db=open_db, keep_backup=keep_backup
        )
        return MigrationResult(
            str(db_path), "applied", counts, backup_path=backup_str, audit_events=tuple(events)
        )
    finally:
        if staging_path.exists():
            staging_path.unlink()
