from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg import sql

from base.agents.history.checkpoint_segment import SegmentMessages
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import IdRow, aquery_all
from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX
from base.lm.harness.session.transcript.record_file import RecordReadBudgetError, UnreadRows
from base.paths import meiva_home
from scripts.data_plane_ops.runtime_timeline_activation.contracts import (
    DEFAULT_VERIFY_TAIL,
    ActivationOutcome,
    ActivationStatus,
    AgentRow,
    EpochRow,
    ExternalPrepared,
    SkipOutcomeError,
    VerificationError,
    ensure_open_epoch,
    load_agent,
    load_open_epoch,
    load_stream,
)
from scripts.data_plane_ops.runtime_timeline_activation.external import (
    activate_external_tx,
    load_active_binding,
    prepare_external,
)
from scripts.data_plane_ops.runtime_timeline_activation.native import (
    activate_native_tx,
    load_native_segments,
    verify_committed_native_bodies,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import SourceUnprovenError

__all__ = [
    "ActivationOutcome",
    "ActivationStatus",
    "activate_agent",
    "activate_batch",
    "main",
    "select_agent_ids",
]


async def _run_activation_tx(
    conn: psycopg.AsyncConnection,
    target: AgentRow,
    effective_epoch: EpochRow,
    *,
    native_segments: Sequence[SegmentMessages],
    external_prepared: ExternalPrepared | None,
    dry_run: bool,
    verify_tail: int,
    default_mode: UserDeliveryMode,
    unread: UnreadRows,
    new_id: Callable[[], UUID],
) -> ActivationOutcome:
    _ = await conn.execute("SET TRANSACTION READ WRITE")
    locked = await load_agent(conn, target.id, default_mode, for_update=not dry_run)
    if locked is None:
        raise SkipOutcomeError(
            ActivationOutcome(
                target.id,
                target.harness,
                target.machine,
                ActivationStatus.FAILED,
                detail="agent disappeared before lock",
            )
        )
    if locked.status == "running":
        raise SkipOutcomeError(
            ActivationOutcome(
                locked.id,
                locked.harness,
                locked.machine,
                ActivationStatus.SKIPPED_RUNNING,
                detail="agent started running during preparation",
            )
        )
    if locked.harness != target.harness or locked.machine != target.machine:
        raise SkipOutcomeError(
            ActivationOutcome(
                locked.id,
                locked.harness,
                locked.machine,
                ActivationStatus.FAILED,
                detail="agent harness or machine changed during preparation",
            )
        )
    locked_stream = await load_stream(conn, target.id)
    if locked_stream is not None and locked_stream.active:
        raise SkipOutcomeError(
            ActivationOutcome(
                locked.id,
                locked.harness,
                locked.machine,
                ActivationStatus.ALREADY_ACTIVE,
                last_seq=locked_stream.last_seq,
                detail="stream activated concurrently",
            )
        )
    live_epoch = await ensure_open_epoch(conn, locked)
    if live_epoch.seq != effective_epoch.seq:
        raise VerificationError("open harness epoch changed during preparation")
    if locked.harness == Harness.MEIVA.value:
        added, head, v2_tail, v1_tail = await activate_native_tx(
            conn, locked, live_epoch, native_segments, verify_tail=verify_tail
        )
    else:
        if external_prepared is None:
            raise VerificationError("missing prepared external payload")
        added, head, v2_tail, v1_tail = await activate_external_tx(
            conn,
            locked,
            live_epoch,
            external_prepared,
            verify_tail=verify_tail,
            unread=unread,
            new_id=new_id,
        )
    return ActivationOutcome(
        locked.id,
        locked.harness,
        locked.machine,
        ActivationStatus.DRY_RUN_OK if dry_run else ActivationStatus.ACTIVATED,
        events_indexed=added,
        last_seq=head,
        verified_tail=v2_tail,
        v1_tail=v1_tail,
        detail="dry-run verified (rolled back)" if dry_run else "ok",
    )


async def _execute_activation_tx(
    conn: psycopg.AsyncConnection,
    target: AgentRow,
    effective_epoch: EpochRow,
    *,
    native_segments: Sequence[SegmentMessages],
    external_prepared: ExternalPrepared | None,
    dry_run: bool,
    verify_tail: int,
    default_mode: UserDeliveryMode,
    unread: UnreadRows,
    new_id: Callable[[], UUID],
) -> ActivationOutcome:
    try:
        async with conn.transaction(force_rollback=dry_run):
            return await _run_activation_tx(
                conn,
                target,
                effective_epoch,
                native_segments=native_segments,
                external_prepared=external_prepared,
                dry_run=dry_run,
                verify_tail=verify_tail,
                default_mode=default_mode,
                unread=unread,
                new_id=new_id,
            )
    except SkipOutcomeError as skip:
        return skip.outcome
    except (VerificationError, psycopg.Error, SourceUnprovenError, ValueError) as exc:
        return ActivationOutcome(
            target.id,
            target.harness,
            target.machine,
            ActivationStatus.FAILED,
            detail=str(exc),
        )


async def _prepare_for_activation(
    conn: psycopg.AsyncConnection,
    dsn: str,
    target: AgentRow,
    epoch: EpochRow | None,
    *,
    home: Path,
    environ: Mapping[str, str],
) -> tuple[tuple[SegmentMessages, ...], ExternalPrepared | None] | ActivationOutcome:
    effective_epoch = epoch or EpochRow(0, target.harness, None, None)
    if target.harness == Harness.MEIVA.value:
        segments = await asyncio.to_thread(load_native_segments, dsn, target.id)
        return segments, None
    existing_binding = (
        await load_active_binding(conn, target.id, effective_epoch.seq, target.machine)
        if target.machine is not None and epoch is not None
        else None
    )
    try:
        prepared = await asyncio.to_thread(
            prepare_external,
            target,
            effective_epoch,
            existing_binding,
            home=home,
            environ=environ,
        )
    except (OSError, SourceUnprovenError, RecordReadBudgetError, ValueError) as exc:
        return ActivationOutcome(
            target.id,
            target.harness,
            target.machine,
            ActivationStatus.FAILED,
            detail=f"prepare failed: {exc}",
        )
    if isinstance(prepared, ActivationOutcome):
        return prepared
    return (), prepared


async def activate_agent(
    dsn: str,
    agent_id: int,
    *,
    home: Path,
    environ: Mapping[str, str],
    dry_run: bool = False,
    verify_tail: int = DEFAULT_VERIFY_TAIL,
    default_mode: UserDeliveryMode = UserDeliveryMode.SDK,
    new_id: Callable[[], UUID],
) -> ActivationOutcome:
    unread = UnreadRows()
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        marker = await (
            await conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = %s", (RUNTIME_TIMELINE_INDEX,)
            )
        ).fetchone()
        if marker is None:
            return ActivationOutcome(
                agent_id, "unknown", None, ActivationStatus.FAILED, detail="V2 schema not applied"
            )
        target = await load_agent(conn, agent_id, default_mode)
        if target is None:
            return ActivationOutcome(
                agent_id, "unknown", None, ActivationStatus.FAILED, detail="agent not found"
            )
        existing_stream = await load_stream(conn, agent_id)
        if existing_stream is not None and existing_stream.active:
            return ActivationOutcome(
                target.id,
                target.harness,
                target.machine,
                ActivationStatus.ALREADY_ACTIVE,
                last_seq=existing_stream.last_seq,
                detail="stream already active",
            )
        if target.status == "running":
            return ActivationOutcome(
                target.id,
                target.harness,
                target.machine,
                ActivationStatus.SKIPPED_RUNNING,
                detail="agent is running; retry once idle",
            )
        epoch = await load_open_epoch(conn, agent_id)
        effective_epoch = epoch or EpochRow(0, target.harness, None, None)
        prepared = await _prepare_for_activation(
            conn, dsn, target, epoch, home=home, environ=environ
        )
        if isinstance(prepared, ActivationOutcome):
            return prepared
        native_segments, external_prepared = prepared
        outcome = await _execute_activation_tx(
            conn,
            target,
            effective_epoch,
            native_segments=native_segments,
            external_prepared=external_prepared,
            dry_run=dry_run,
            verify_tail=verify_tail,
            default_mode=default_mode,
            unread=unread,
            new_id=new_id,
        )

    if (
        not dry_run
        and outcome.status is ActivationStatus.ACTIVATED
        and target.harness == Harness.MEIVA.value
    ):
        try:
            await asyncio.to_thread(verify_committed_native_bodies, dsn, agent_id, verify_tail)
        except VerificationError as exc:
            return ActivationOutcome(
                target.id,
                target.harness,
                target.machine,
                ActivationStatus.FAILED,
                events_indexed=outcome.events_indexed,
                last_seq=outcome.last_seq,
                detail=str(exc),
            )
    return outcome


async def select_agent_ids(
    dsn: str,
    *,
    agent_ids: Sequence[int] = (),
    visible_only: bool = False,
    machine: str | None = None,
) -> list[int]:
    clauses: list[sql.SQL] = []
    params: list[object] = []
    if agent_ids:
        clauses.append(sql.SQL("id = ANY(%s)"))
        params.append(list(agent_ids))
    if visible_only:
        clauses.append(sql.SQL("display_to_user = TRUE"))
    if machine is not None:
        clauses.append(sql.SQL("machine = %s"))
        params.append(machine)
    query: sql.Composable = sql.SQL("SELECT id FROM agents_meta")
    if clauses:
        query = query + sql.SQL(" WHERE ") + sql.SQL(" AND ").join(clauses)
    query = query + sql.SQL(" ORDER BY id ASC")
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        rows = await aquery_all(conn, IdRow, query, params)
        return [row.id for row in rows]


async def activate_batch(
    dsn: str,
    *,
    agent_ids: Sequence[int] = (),
    visible_only: bool = False,
    machine: str | None = None,
    home: Path,
    environ: Mapping[str, str],
    dry_run: bool = False,
    verify_tail: int = DEFAULT_VERIFY_TAIL,
    default_mode: UserDeliveryMode = UserDeliveryMode.SDK,
    new_id: Callable[[], UUID],
) -> list[ActivationOutcome]:
    selected = await select_agent_ids(
        dsn, agent_ids=agent_ids, visible_only=visible_only, machine=machine
    )
    outcomes: list[ActivationOutcome] = []
    for aid in selected:
        outcomes.append(
            await activate_agent(
                dsn,
                aid,
                home=home,
                environ=environ,
                dry_run=dry_run,
                verify_tail=verify_tail,
                default_mode=default_mode,
                new_id=new_id,
            )
        )
    return outcomes


class _Args(argparse.Namespace):
    agent_id: list[int]
    visible_only: bool
    machine: str | None
    all_agents: bool
    dry_run: bool
    dsn: str | None
    home: Path | None
    verify_tail: int


def _parse_args(argv: list[str]) -> _Args:
    parser = argparse.ArgumentParser(
        description="Idempotently backfill and activate Timeline V2 for existing agents."
    )
    _ = parser.add_argument(
        "--agent-id",
        type=int,
        action="append",
        default=[],
        help="Target agent ID (repeatable).",
    )
    _ = parser.add_argument(
        "--visible-only",
        action="store_true",
        help="Select only agents with display_to_user = TRUE.",
    )
    _ = parser.add_argument(
        "--machine",
        type=str,
        default=None,
        help="Select only agents assigned to this machine.",
    )
    _ = parser.add_argument(
        "--all",
        dest="all_agents",
        action="store_true",
        help="Allow selecting all agents when no filter is passed.",
    )
    _ = parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Project, index, and self-check inside a rolled-back transaction without committing.",
    )
    _ = parser.add_argument(
        "--dsn",
        type=str,
        default=None,
        help="PostgreSQL DSN (defaults to MEIVA_DB_URL).",
    )
    _ = parser.add_argument(
        "--home",
        type=Path,
        default=None,
        help="Meiva home directory (defaults to MEIVA_HOME / ~/.meiva).",
    )
    _ = parser.add_argument(
        "--verify-tail",
        type=int,
        default=DEFAULT_VERIFY_TAIL,
        help="Number of tail items to cross-check against V1 after activation.",
    )
    args = _Args()
    _ = parser.parse_args(argv, namespace=args)
    if not (args.agent_id or args.visible_only or args.machine or args.all_agents):
        parser.error("Specify at least one of --agent-id, --visible-only, --machine, or --all.")
    return args


def _format_outcome(outcome: ActivationOutcome) -> str:
    return (
        f"agent={outcome.agent_id} harness={outcome.harness} machine={outcome.machine or '-'} "
        f"status={outcome.status.value} events_indexed={outcome.events_indexed} "
        f"last_seq={outcome.last_seq} verify_tail={outcome.verified_tail}/{outcome.v1_tail} "
        f"detail={outcome.detail}"
    )


def main(
    argv: list[str],
    *,
    environ: Mapping[str, str],
    default_home: Path,
    new_id: Callable[[], UUID] = uuid4,
) -> int:
    args = _parse_args(argv)
    dsn = args.dsn or environ.get("MEIVA_DB_URL")
    if not dsn:
        raise ValueError("Pass --dsn or set MEIVA_DB_URL before running activation")
    home = args.home or default_home
    outcomes = asyncio.run(
        activate_batch(
            dsn,
            agent_ids=args.agent_id,
            visible_only=args.visible_only,
            machine=args.machine,
            home=home,
            environ=environ,
            dry_run=args.dry_run,
            verify_tail=args.verify_tail,
            new_id=new_id,
        )
    )
    counts: dict[ActivationStatus, int] = dict.fromkeys(ActivationStatus, 0)
    for outcome in outcomes:
        counts[outcome.status] += 1
        print(_format_outcome(outcome))
    summary = " ".join(f"{status.value}={counts[status]}" for status in ActivationStatus)
    print(f"summary total={len(outcomes)} {summary}")
    return 1 if counts[ActivationStatus.FAILED] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(
        main(
            sys.argv[1:],
            environ=dict(os.environ),
            default_home=meiva_home(),
        )
    )
