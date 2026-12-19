"""Project closed delivery turns and write their publication, usage and sequence rows.

Drivers hand the service a closed record or checkpoint observation. This module expands the
combined delivery keys to their ordered inbox rows, reads the record/checkpoint evidence (reply,
work steps and usage) and writes the projected turn in the caller's transaction.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal

from base.agents.history.runtime_locators import RecordHarness
from base.agents.history.timeline_item import TimelineItem
from base.agents.to_user.delivery.sqlite_store import PublicationMode
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from base.log import logger
from meiva.input_composer.reply_visibility import invalid_reply_text
from services.agent_runner.agent_host.invocation.host_local import (
    public_reply,
    public_reply_blocks,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    record_directory_activity,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnResult,
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnStatus,
    TurnObservation,
)
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    agy_turn_for_identity,
    analyze_agy_record,
    read_agy_turn_reply_blocks,
    read_agy_turn_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    claude_turn_for_identity,
    load_claude_context,
    prove_host_turn,
    read_claude_turn_reply,
    read_claude_turn_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    analyze_codex_record,
    prove_codex_host_turn,
    read_codex_turn_reply,
    read_codex_turn_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import (
    HostUsageRow,
    extract_agy_planner_usage,
    extract_provider_turn_usage,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    read_delivery_batches,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    attach_projected_reply_publication,
    write_projected_turn,
)
from services.agent_runner.agent_host.invocation.settlement.usage_rows import upsert_usage_rows

type ReplyMode = Literal["naive", "prefix"]


@dataclass(frozen=True, slots=True)
class RecordProfile:
    harness: ProjectedHarness
    provider_home: Path | None = None
    workspace: Path | None = None
    fallback_model: str | None = None
    meiva_database: Path | None = None
    meiva_thread_id: str | None = None


@dataclass(frozen=True, slots=True)
class TurnEvidencePlan:
    work_steps: tuple[TimelineItem, ...]
    has_reply: bool
    reply_mode: ReplyMode
    usage_rows: tuple[HostUsageRow, ...]
    reply_text: str | None = None
    invalid_visibility: bool = False


def _default_prices() -> PriceBook:
    return PriceBook(load_archive(), {})


def inbox_operations(conn: Connection) -> dict[str, int]:
    rows = object_sequence(conn.execute("SELECT id, inbox_operation_id FROM host_inbox").fetchall())
    result: dict[str, int] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, str() as operation):
                result[operation] = inbox_id
            case _:
                raise ValueError("Malformed inbox operation row")
    return result


def expand_members(
    observation: TurnObservation,
    batches: Mapping[str, tuple[int, ...]],
    operations: Mapping[str, int],
) -> tuple[int, ...]:
    members: list[int] = []
    for key in observation.input_keys:
        found = batches.get(key)
        if found is None:
            inbox_id = operations.get(key)
            if inbox_id is None:
                continue
            found = (inbox_id,)
        for inbox_id in found:
            if inbox_id not in members:
                members.append(inbox_id)
    return tuple(members)


def record_keys(conn: Connection, batches: Mapping[str, tuple[int, ...]]) -> tuple[str, ...]:
    keys = list(batches)
    keys.extend(inbox_operations(conn))
    return tuple(dict.fromkeys(keys))


def resolve_members(conn: Connection, observation: TurnObservation) -> tuple[tuple[int, str], ...]:
    batches = read_delivery_batches(conn)
    operations = inbox_operations(conn)
    ids = expand_members(observation, batches, operations)
    if not ids:
        return ()
    rows = object_sequence(
        conn.execute(
            "SELECT id, inbox_operation_id FROM host_inbox "
            "WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(ids)),),
        ).fetchall()
    )
    by_id: dict[int, str] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, str() as operation):
                by_id[inbox_id] = operation
            case _:
                raise ValueError("Malformed inbox operation row")
    return tuple((inbox_id, by_id[inbox_id]) for inbox_id in ids if inbox_id in by_id)


def latest_projected_turn(conn: Connection) -> ProjectedTurn | None:
    """The latest completed projected turn, skipping failed or interrupted attempts."""
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_projected_turn_inputs'"
        ).fetchone()
        is None
    ):
        return None
    row = object_of(
        conn.execute(
            """
            SELECT t.turn_key
            FROM host_projected_turns AS t
            JOIN host_projected_turn_inputs AS i ON i.turn_key = t.turn_key
            WHERE t.status = 'completed'
            GROUP BY t.turn_key
            ORDER BY MAX(i.inbox_id) DESC
            LIMIT 1
            """
        ).fetchone
    )
    match row:
        case (str() as turn_key,):
            from services.agent_runner.agent_host.invocation.settlement.projection_store import (
                read_projected_turn,
            )

            return read_projected_turn(conn, turn_key)
        case None:
            return None
        case _:
            raise ValueError("Malformed projected turn row")


def _proof_result(
    harness: RecordHarness | Literal["meiva"],
    session_id: str,
    provider_turn_id: str,
    evidence_ref: str,
    *,
    has_reply: bool,
) -> HostTurnResult:
    return HostTurnResult(
        harness=harness,
        session_id=session_id,
        provider_turn_id=provider_turn_id,
        evidence_ref=evidence_ref,
        reply_ref=evidence_ref if has_reply else None,
        reply_mode="prefix",
    )


def _claude_plan(
    profile: RecordProfile,
    observation: TurnObservation,
    keys: Sequence[str],
    *,
    primary_inbox_id: int,
    now: datetime,
    prices: PriceBook,
) -> TurnEvidencePlan:
    if profile.provider_home is None or profile.workspace is None:
        raise ValueError("Claude record source is unavailable")
    home, workspace = profile.provider_home, profile.workspace
    result = observation.result
    context = load_claude_context(home, workspace, result.session_id, keys)
    if context is None:
        raise ValueError("Claude session record is missing")
    turn = claude_turn_for_identity(context, result.provider_turn_id)
    raw = read_claude_turn_reply(context, result.provider_turn_id)
    reply = public_reply(raw, "prefix")
    root = turn.inputs[0] if turn.inputs else observation.input_keys[0]
    replayed = read_claude_turn_reply_with_work(
        context, result.provider_turn_id, root, public_text=lambda t: public_reply(t, "prefix")
    )
    work = () if replayed is None else replayed[1]
    usage: tuple[HostUsageRow, ...] = ()
    try:
        evidence = prove_host_turn(
            home,
            workspace,
            result.session_id,
            root,
            input_keys=tuple(turn.inputs),
        )
        model = _proof_result(
            "claude_code",
            result.session_id,
            result.provider_turn_id,
            evidence.model_dump_json(),
            has_reply=reply is not None,
        )
        usage = extract_provider_turn_usage(
            home=home,
            workspace=workspace,
            result=model,  # pyright: ignore[reportArgumentType]
            inbox_id=primary_inbox_id,
            fallback_model=profile.fallback_model,
            fallback_time=now,
            prices=prices,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        logger.opt(exception=error).warning("Claude turn usage evidence unavailable")
        usage = ()
    return TurnEvidencePlan(
        work,
        reply is not None,
        "prefix",
        usage,
        reply,
        observation.result.provider_status is None and invalid_reply_text(raw),
    )


def _codex_plan(
    profile: RecordProfile,
    observation: TurnObservation,
    keys: Sequence[str],
    *,
    primary_inbox_id: int,
    now: datetime,
    prices: PriceBook,
) -> TurnEvidencePlan:
    if profile.provider_home is None:
        raise ValueError("Codex record source is unavailable")
    home = profile.provider_home
    result = observation.result
    analysis = analyze_codex_record(home, result.session_id, keys)
    if analysis is None:
        raise ValueError("Codex rollout is missing")
    turn = next(
        (item for item in analysis.ledger.turns if item.turn == result.provider_turn_id), None
    )
    inputs = () if turn is None else tuple(turn.inputs)
    raw = read_codex_turn_reply(analysis, result.provider_turn_id)
    reply = public_reply(raw, "prefix")
    root = inputs[0] if inputs else observation.input_keys[0]
    replayed = read_codex_turn_reply_with_work(
        analysis,
        result.provider_turn_id,
        root,
        public_text=lambda t: public_reply(t, "prefix"),
    )
    work = () if replayed is None else replayed[1]
    usage: tuple[HostUsageRow, ...] = ()
    try:
        evidence = prove_codex_host_turn(
            home,
            result.session_id,
            result.provider_turn_id,
            root,
            input_keys=inputs,
        )
        model = _proof_result(
            "codex",
            result.session_id,
            result.provider_turn_id,
            evidence.model_dump_json(),
            has_reply=reply is not None,
        )
        usage = extract_provider_turn_usage(
            home=home,
            workspace=Path(),
            result=model,  # pyright: ignore[reportArgumentType]
            inbox_id=primary_inbox_id,
            fallback_model=profile.fallback_model,
            fallback_time=now,
            prices=prices,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        logger.opt(exception=error).warning("Claude turn usage evidence unavailable")
        usage = ()
    return TurnEvidencePlan(
        work,
        reply is not None,
        "prefix",
        usage,
        reply,
        observation.result.provider_status is None and invalid_reply_text(raw),
    )


def _agy_plan(
    profile: RecordProfile,
    observation: TurnObservation,
    keys: Sequence[str],
    *,
    primary_inbox_id: int,
    now: datetime,
    prices: PriceBook,
) -> TurnEvidencePlan:
    if profile.provider_home is None:
        raise ValueError("Antigravity record source is unavailable")
    home = profile.provider_home
    result = observation.result
    analysis = analyze_agy_record(home, result.session_id, keys)
    if analysis is None:
        raise ValueError("Antigravity record is missing")
    turn = agy_turn_for_identity(analysis, result.provider_turn_id)
    blocks = read_agy_turn_reply_blocks(analysis, result.provider_turn_id)
    reply = public_reply_blocks(blocks, "prefix")
    root = turn.turn.inputs[0] if turn.turn.inputs else observation.input_keys[0]
    replayed = read_agy_turn_reply_with_work(
        analysis,
        result.provider_turn_id,
        root,
        project_reply=lambda items: public_reply_blocks(items, "prefix"),
    )
    work = () if replayed is None else replayed[1]
    from base.lm.harness.session.evidence.record import RecordRow

    rows = tuple(
        RecordRow(row.offset, row.end, row.row)
        for row in analysis.rows
        if row.offset in turn.planner_offsets
    )
    usage = extract_agy_planner_usage(
        rows,
        session_id=result.session_id,
        start=turn.start,
        inbox_id=primary_inbox_id,
        fallback_model=profile.fallback_model,
        fallback_time=now,
        prices=prices,
    )
    return TurnEvidencePlan(
        work,
        reply is not None,
        "prefix",
        usage,
        reply,
        observation.result.provider_status is None and any(map(invalid_reply_text, blocks)),
    )


def plan_turn_evidence(
    conn: Connection,
    profile: RecordProfile,
    observation: TurnObservation,
    *,
    primary_inbox_id: int,
    now: datetime,
    prices: PriceBook | None = None,
) -> TurnEvidencePlan:
    if profile.harness == "meiva":
        return TurnEvidencePlan(
            work_steps=(), has_reply=False, reply_mode="naive", usage_rows=(), reply_text=None
        )
    batches = read_delivery_batches(conn)
    keys = record_keys(conn, batches)
    book = _default_prices() if prices is None else prices
    if profile.harness not in ("claude_code", "codex", "antigravity"):
        return TurnEvidencePlan(
            work_steps=(), has_reply=False, reply_mode="prefix", usage_rows=(), reply_text=None
        )
    try:
        if profile.harness == "claude_code":
            return _claude_plan(
                profile, observation, keys, primary_inbox_id=primary_inbox_id, now=now, prices=book
            )
        if profile.harness == "codex":
            return _codex_plan(
                profile, observation, keys, primary_inbox_id=primary_inbox_id, now=now, prices=book
            )
        return _agy_plan(
            profile, observation, keys, primary_inbox_id=primary_inbox_id, now=now, prices=book
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        logger.opt(exception=error).warning(
            "Projected turn {} evidence unavailable: {}",
            observation.turn_key,
            type(error).__name__,
        )
        return TurnEvidencePlan(
            work_steps=(), has_reply=False, reply_mode="prefix", usage_rows=(), reply_text=None
        )


def write_projection(
    conn: Connection,
    observation: TurnObservation,
    *,
    profile: RecordProfile,
    now: datetime,
    work_steps: tuple[TimelineItem, ...] = (),
    has_reply: bool = False,
    reply_mode: ReplyMode | None = None,
    usage_rows: Sequence[HostUsageRow] = (),
) -> ProjectedTurn | None:
    batches = read_delivery_batches(conn)
    operations = inbox_operations(conn)
    member_ids = expand_members(observation, batches, operations)
    if not member_ids:
        return None
    primary = member_ids[0]
    turn = ProjectedTurn(
        observation.turn_key,
        observation.status,
        observation.result,
        None,
        observation.failure_reason,
        observation.failure_detail,
        observation.started_at,
        observation.ended_at,
    )
    stored = write_projected_turn(conn, turn, inbox_ids=member_ids, work_steps=work_steps)
    mode: PublicationMode = reply_mode or ("prefix" if profile.harness != "meiva" else "naive")
    if (
        stored.status is ProjectedTurnStatus.COMPLETED
        and has_reply
        and stored.publication_id is None
    ):
        primary_row = object_of(
            conn.execute(
                "SELECT i.inbox_id, inbox.inbox_operation_id "
                "FROM host_projected_turn_inputs AS i "
                "JOIN host_inbox AS inbox ON inbox.id = i.inbox_id "
                "WHERE i.turn_key = ? ORDER BY i.ordinal, i.inbox_id LIMIT 1",
                (stored.turn_key,),
            ).fetchone
        )
        match primary_row:
            case (int() as _inbox_id, str() as primary_operation):
                pass
            case None:
                raise ValueError("A projected reply has no primary inbox input")
            case _:
                raise ValueError("Malformed projected primary input row")
        _ = attach_projected_reply_publication(
            conn,
            stored.turn_key,
            inbox_operation_id=primary_operation,
            mode=mode,
            created_at=now,
        )
    if usage_rows:
        _ = upsert_usage_rows(conn, [replace(row, turn_inbox_id=primary) for row in usage_rows])
    record_directory_activity(conn, now)
    return stored


__all__ = [
    "RecordProfile",
    "TurnEvidencePlan",
    "expand_members",
    "inbox_operations",
    "latest_projected_turn",
    "plan_turn_evidence",
    "record_keys",
    "resolve_members",
    "write_projection",
]
