from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import UUID, uuid4

import psycopg

from base.api_contracts.agent_contract import Harness
from base.db.rows import aquery_all, aquery_one
from base.lm.harness.antigravity.timing_store import MAX_SIDECAR_BYTES
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    RecordReadBudgetError,
)
from base.paths import harness_sessions_dir, meiva_home
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    available,
    insert_sources,
    publish_binding,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ReadBudget,
    SourceCut,
    SourceStamp,
    SourceUnprovenError,
    pin_cuts,
    probe,
)
from services.agent_runner.agent_host.scheduling.record_recovery.locators import (
    locate_session,
    validate_session_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    SourceRegistration,
)

__all__ = [
    "BackfillOutcome",
    "BackfillStatus",
    "backfill_ended_epoch_binding",
    "main",
]

_READ_LIMITS = ReadBudget(
    max_bytes=BLOCK_BYTES,
    max_rows=256,
    max_prefix_bytes=None,
    max_row_bytes=MAX_BLOCK_BYTES,
    max_sidecar_bytes=MAX_SIDECAR_BYTES,
)

_AGENT_QUERY = """
SELECT id AS agent_id, machine,
       COALESCE((to_jsonb(agents_meta)->>'transfer_revision')::bigint, 0) AS placement_revision
FROM agents_meta WHERE id = %s
"""
_AGENT_QUERY_FOR_UPDATE = """
SELECT id AS agent_id, machine,
       COALESCE((to_jsonb(agents_meta)->>'transfer_revision')::bigint, 0) AS placement_revision
FROM agents_meta WHERE id = %s FOR UPDATE
"""


class BackfillStatus(StrEnum):
    ALREADY_BOUND = "already_bound"
    DRY_RUN_OK = "dry_run_ok"
    APPLIED = "applied"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class _AgentInfo:
    agent_id: int
    machine: str | None
    placement_revision: int


@dataclass(frozen=True, slots=True)
class _EpochInfo:
    seq: int
    harness: str
    session_id: str | None
    source_start: int | None
    source_end: int | None
    ended: bool
    has_binding: bool
    min_binding_epoch: int | None


@dataclass(frozen=True, slots=True)
class _ValidatedTarget:
    agent_id: int
    machine: str
    placement_revision: int
    epoch: int
    harness: str
    session_id: str
    source_start: int
    source_end: int


@dataclass(frozen=True, slots=True)
class _NeighborRange:
    epoch: int
    epoch_start: int
    complete_position: int
    effective_end: int | None


@dataclass(frozen=True, slots=True)
class _ComputedPlan:
    spec: BindingSpec
    source: SourceRegistration
    file_stamp: SourceStamp
    range_end: int


@dataclass(frozen=True, slots=True)
class BackfillOutcome:
    agent_id: int
    epoch: int
    status: BackfillStatus
    detail: str
    plan: _ComputedPlan | None = None


async def _load_agent_and_epoch(
    conn: psycopg.AsyncConnection, agent_id: int, epoch: int, *, for_update: bool = False
) -> tuple[_AgentInfo | None, _EpochInfo | None]:
    agent = await aquery_one(
        conn,
        _AgentInfo,
        _AGENT_QUERY_FOR_UPDATE if for_update else _AGENT_QUERY,
        (agent_id,),
    )
    if agent is None:
        return None, None
    ep = await aquery_one(
        conn,
        _EpochInfo,
        """
        SELECT e.seq, e.harness, e.session_id, e.source_start, e.source_end,
               e.ended_at IS NOT NULL AS ended,
               EXISTS (
                   SELECT 1 FROM runtime_record_bindings b
                   WHERE b.agent_id = e.agent_id AND b.epoch = e.seq
               ) AS has_binding,
               (
                   SELECT MIN(b.epoch) FROM runtime_record_bindings b
                   WHERE b.agent_id = e.agent_id
               ) AS min_binding_epoch
        FROM agent_harness_epochs e
        WHERE e.agent_id = %s AND e.seq = %s
        """,
        (agent_id, epoch),
    )
    return agent, ep


def _validate_target(
    agent_id: int, epoch: int, agent: _AgentInfo | None, ep: _EpochInfo | None
) -> _ValidatedTarget | BackfillOutcome:
    if agent is None:
        return BackfillOutcome(agent_id, epoch, BackfillStatus.REFUSED, "agent not found")
    if not agent.machine:
        return BackfillOutcome(
            agent_id, epoch, BackfillStatus.REFUSED, "agent has no machine assignment"
        )
    if ep is None:
        return BackfillOutcome(agent_id, epoch, BackfillStatus.REFUSED, "harness epoch not found")
    if ep.has_binding:
        return BackfillOutcome(
            agent_id, epoch, BackfillStatus.ALREADY_BOUND, "epoch already has a record binding"
        )
    if ep.min_binding_epoch is not None and ep.seq < ep.min_binding_epoch:
        return BackfillOutcome(
            agent_id,
            epoch,
            BackfillStatus.REFUSED,
            f"epoch {ep.seq} precedes earliest bound epoch {ep.min_binding_epoch} (pre-V2 history)",
        )
    if ep.harness == Harness.MEIVA.value:
        return BackfillOutcome(
            agent_id,
            epoch,
            BackfillStatus.REFUSED,
            "native meiva epoch does not use record bindings",
        )
    if not ep.ended:
        return BackfillOutcome(
            agent_id, epoch, BackfillStatus.REFUSED, "epoch has not ended (ended_at IS NULL)"
        )
    if ep.source_start is None or ep.source_end is None:
        return BackfillOutcome(
            agent_id,
            epoch,
            BackfillStatus.REFUSED,
            f"epoch missing byte bounds (source_start={ep.source_start}, source_end={ep.source_end})",
        )
    if ep.source_start >= ep.source_end:
        return BackfillOutcome(
            agent_id,
            epoch,
            BackfillStatus.REFUSED,
            f"epoch has no record bytes to recover (source_start={ep.source_start} >= source_end={ep.source_end})",
        )
    if not ep.session_id:
        return BackfillOutcome(agent_id, epoch, BackfillStatus.REFUSED, "epoch has no session_id")
    return _ValidatedTarget(
        agent_id=agent.agent_id,
        machine=agent.machine,
        placement_revision=agent.placement_revision,
        epoch=ep.seq,
        harness=ep.harness,
        session_id=ep.session_id,
        source_start=ep.source_start,
        source_end=ep.source_end,
    )


def _compute_plan(
    target: _ValidatedTarget,
    *,
    home: Path,
    environ: Mapping[str, str],
    new_id: Callable[[], UUID],
) -> _ComputedPlan | str:
    try:
        validate_session_id(target.session_id)
    except ValueError as exc:
        return f"invalid session_id: {exc}"
    registry = FileSessionRegistry(harness_sessions_dir(home=home))
    stored = registry.load(target.agent_id, harness=target.harness)
    if stored is not None and stored.session_id == target.session_id:
        record = stored
    else:
        record = SessionRecord(
            target.agent_id,
            target.session_id,
            str(home / "workspaces" / str(target.agent_id)),
            "",
            "",
            "",
            target.harness,
            1,
        )
    local = locate_session(record, environ=environ, meiva_home=home)
    if local is None or not local.record.is_file():
        return (
            f"record file for harness={target.harness} session={target.session_id} "
            f"not found on this host (expected machine={target.machine})"
        )
    try:
        stamp = probe(local.record)
        cuts = pin_cuts(local.record, {target.source_start, target.source_end}, _READ_LIMITS)
    except (OSError, SourceUnprovenError, RecordReadBudgetError) as exc:
        return f"cannot verify record cuts [{target.source_start}, {target.source_end}]: {exc}"
    if stamp is None:
        return f"record file disappeared while probing: {local.record}"
    start_cut: SourceCut = cuts[target.source_start]
    end_cut: SourceCut = cuts[target.source_end]
    binding_id = new_id()
    spec = BindingSpec(
        binding_id=binding_id,
        agent_id=target.agent_id,
        epoch=target.epoch,
        session_id=target.session_id,
        harness=target.harness,
        machine=target.machine,
        placement_revision=target.placement_revision,
        process_generation=record.generation,
        clone_floor_ref=None if local.fork_floor_ref is None else str(local.fork_floor_ref),
    )
    source = SourceRegistration(
        kind=RECORD,
        identity=f"{target.harness}:{target.session_id}",
        path=local.record,
        revision=target.session_id,
        start=start_cut,
        settled=start_cut,
        handoff=end_cut,
        range_end=end_cut.position,
    )
    return _ComputedPlan(spec=spec, source=source, file_stamp=stamp, range_end=end_cut.position)


async def _check_disjoint_neighbors(
    conn: psycopg.AsyncConnection, plan: _ComputedPlan
) -> str | None:
    neighbors = await aquery_all(
        conn,
        _NeighborRange,
        """
        SELECT b.epoch, w.epoch_start, w.complete_position,
               COALESCE(w.range_end, e.source_end) AS effective_end
        FROM runtime_source_watermarks w
        JOIN runtime_record_bindings b USING (binding_id)
        JOIN agent_harness_epochs e ON e.agent_id = b.agent_id AND e.seq = b.epoch
        WHERE w.source_kind = 'record' AND b.agent_id = %s AND b.machine = %s
          AND (w.source_identity = %s OR w.locator = %s)
        ORDER BY b.epoch
        """,
        (
            plan.spec.agent_id,
            plan.spec.machine,
            plan.source.identity,
            str(plan.source.path),
        ),
    )
    start = plan.source.start.position
    end = plan.range_end
    for neighbor in neighbors:
        if neighbor.epoch < plan.spec.epoch:
            if neighbor.complete_position > start or (
                neighbor.effective_end is not None and neighbor.effective_end > start
            ):
                return (
                    f"overlaps earlier epoch {neighbor.epoch} "
                    f"(complete_position={neighbor.complete_position}, "
                    f"effective_end={neighbor.effective_end} > start={start})"
                )
        elif neighbor.epoch > plan.spec.epoch and neighbor.epoch_start < end:
            return (
                f"overlaps later epoch {neighbor.epoch} "
                f"(epoch_start={neighbor.epoch_start} < end={end})"
            )
    return None


async def _apply_plan(
    conn: psycopg.AsyncConnection,
    agent_id: int,
    epoch: int,
    plan: _ComputedPlan,
) -> BackfillOutcome:
    async with conn.transaction():
        agent, ep = await _load_agent_and_epoch(conn, agent_id, epoch, for_update=True)
        validated = _validate_target(agent_id, epoch, agent, ep)
        if isinstance(validated, BackfillOutcome):
            return validated
        overlap = await _check_disjoint_neighbors(conn, plan)
        if overlap is not None:
            return BackfillOutcome(agent_id, epoch, BackfillStatus.REFUSED, overlap, plan)
        published = await publish_binding(conn, plan.spec, "recovering")
        if not published:
            return BackfillOutcome(
                agent_id,
                epoch,
                BackfillStatus.REFUSED,
                "binding publication conflicted with an existing row",
                plan,
            )
        await insert_sources(conn, plan.spec.binding_id, (plan.source,))
    return BackfillOutcome(
        agent_id,
        epoch,
        BackfillStatus.APPLIED,
        "inserted recovering binding and record watermark",
        plan,
    )


async def backfill_ended_epoch_binding(
    dsn: str,
    agent_id: int,
    epoch: int,
    *,
    home: Path,
    environ: Mapping[str, str],
    apply: bool = False,
    new_id: Callable[[], UUID] = uuid4,
) -> BackfillOutcome:
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        if not await available(conn):
            return BackfillOutcome(
                agent_id,
                epoch,
                BackfillStatus.REFUSED,
                "runtime_record_bindings schema not applied",
            )
        agent, ep = await _load_agent_and_epoch(conn, agent_id, epoch)
        validated = _validate_target(agent_id, epoch, agent, ep)
        if isinstance(validated, BackfillOutcome):
            return validated
        computed = await asyncio.to_thread(
            _compute_plan, validated, home=home, environ=environ, new_id=new_id
        )
        if isinstance(computed, str):
            return BackfillOutcome(agent_id, epoch, BackfillStatus.REFUSED, computed)
        overlap = await _check_disjoint_neighbors(conn, computed)
        if overlap is not None:
            return BackfillOutcome(agent_id, epoch, BackfillStatus.REFUSED, overlap, computed)
        if not apply:
            return BackfillOutcome(
                agent_id,
                epoch,
                BackfillStatus.DRY_RUN_OK,
                "dry-run verified; re-run with --apply to write",
                computed,
            )
        return await _apply_plan(conn, agent_id, epoch, computed)


def _format_outcome(outcome: BackfillOutcome) -> str:
    lines = [
        f"agent={outcome.agent_id} epoch={outcome.epoch} "
        f"status={outcome.status.value} detail={outcome.detail}"
    ]
    if outcome.plan is not None:
        spec = outcome.plan.spec
        src = outcome.plan.source
        dev, ino, size, mtime_ns, ctime_ns = outcome.plan.file_stamp
        lines.extend(
            [
                f"  file: {src.path} (size={size} dev={dev} ino={ino} mtime_ns={mtime_ns} ctime_ns={ctime_ns})",
                f"  binding: binding_id={spec.binding_id} harness={spec.harness} "
                f"session_id={spec.session_id} machine={spec.machine} "
                f"placement_revision={spec.placement_revision} "
                f"process_generation={spec.process_generation} state=recovering",
                f"  watermark: kind={src.kind} identity={src.identity} "
                f"start=({src.start.position}, ord={src.start.ordinal}, anchor={src.start.anchor_digest}) "
                f"end=({src.handoff.position}, ord={src.handoff.ordinal}, anchor={src.handoff.anchor_digest})",
            ]
        )
    return "\n".join(lines)


class _Args(argparse.Namespace):
    agent_id: int
    epoch: int
    apply: bool
    dsn: str | None
    home: Path | None


def _parse_args(argv: list[str]) -> _Args:
    parser = argparse.ArgumentParser(
        description=(
            "Compute cuts on disk and insert a recovering runtime_record_bindings row "
            "for an ended external epoch missing a binding (dry-run by default)."
        )
    )
    _ = parser.add_argument("--agent-id", type=int, required=True, help="Target agent ID.")
    _ = parser.add_argument("--epoch", type=int, required=True, help="Target ended epoch seq.")
    _ = parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the recovering binding and record watermark (default is dry-run).",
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
    args = _Args()
    _ = parser.parse_args(argv, namespace=args)
    return args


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
        raise ValueError("Pass --dsn or set MEIVA_DB_URL before running backfill")
    outcome = asyncio.run(
        backfill_ended_epoch_binding(
            dsn,
            args.agent_id,
            args.epoch,
            home=args.home or default_home,
            environ=environ,
            apply=args.apply,
            new_id=new_id,
        )
    )
    print(_format_outcome(outcome))
    return 1 if outcome.status is BackfillStatus.REFUSED else 0


if __name__ == "__main__":
    raise SystemExit(
        main(
            sys.argv[1:],
            environ=dict(os.environ),
            default_home=meiva_home(),
        )
    )
