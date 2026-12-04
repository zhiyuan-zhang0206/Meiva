from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import sys
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

import psycopg
from psycopg.rows import DictRow, class_row, dict_row
from pydantic import BaseModel

from base.agents.history.checkpoint_segment import read_native_body_batch
from base.agents.history.runtime_locators import (
    MAX_BODY_BATCH,
    RECORD_BODY_CAPABILITY,
    NativeBodyBatch,
)
from base.agents.history.timeline_item import ResolvedTimelineBody
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.runtime_events import reader
from base.agents.to_user.delivery.store import delivery_mode
from base.api_contracts.runtime_event import RuntimeBodyState
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import SYSTEM_TIMERS
from base.config import ConfigBoot
from base.db.rows import IdRow, aquery_all, query_all
from base.host.boundary.json_values import is_object_list
from ops.cluster.rpc import ClusterOpFailed, ClusterOpUnreachable, RpcClient
from ops.rpc_schemas import HarnessTimelineReadRequest, RecordBodyBatchResult
from scripts.data_plane_ops.runtime_timeline_activation.time_derivation import (
    derive_agent_desired_times,
    diff_time_updates,
    normalize_db_ts,
    select_work,
)

__all__ = [
    "AgentBackfillOutcome",
    "BackfillSummary",
    "BackfillUnresolvedDetail",
    "ClusterExternalBodyFetcher",
    "backfill_agent",
    "backfill_all",
    "main",
]

type NativeBodyReader = Callable[
    [psycopg.Connection[DictRow], NativeBodyBatch],
    tuple[ResolvedTimelineBody, ...],
]
type ExternalBodyFetcher = Callable[
    [reader.RecordBinding, list[reader.EventRow], UserDeliveryMode],
    Awaitable[dict[int, ResolvedTimelineBody]],
]


class _EpochStartRow(BaseModel):
    seq: int
    started_at: datetime


class _MachineUrlRow(BaseModel):
    name: str
    gateway_url: str | None


def _empty_reasons() -> dict[str, int]:
    return {}


def _empty_date_reasons() -> dict[tuple[str, str], int]:
    return {}


@dataclass(frozen=True)
class BackfillUnresolvedDetail:
    agent_id: int
    unresolved_rows: int
    reasons: Mapping[str, int]
    by_date_reason: Mapping[tuple[str, str], int] = field(default_factory=_empty_date_reasons)


@dataclass(frozen=True)
class AgentBackfillOutcome:
    agent_id: int
    total_rows: int
    updated_rows: int
    unchanged_rows: int
    skipped_timed: int
    unresolved_rows: int
    unresolved_reasons: Mapping[str, int] = field(default_factory=_empty_reasons)
    unresolved_by_date_reason: Mapping[tuple[str, str], int] = field(
        default_factory=_empty_date_reasons
    )


@dataclass(frozen=True)
class BackfillSummary:
    agents_scanned: int
    agents_updated: int
    updated_rows: int
    unchanged_rows: int
    skipped_timed: int
    unresolved_rows: int
    unresolved_agents: tuple[BackfillUnresolvedDetail, ...]
    outcomes: tuple[AgentBackfillOutcome, ...]


class ClusterExternalBodyFetcher:
    def __init__(
        self,
        rpc: RpcClient,
        machine_urls: Mapping[str, str],
        *,
        timeout_s: float = 15.0,
    ) -> None:
        self._rpc = rpc
        self._machine_urls = dict(machine_urls)
        self._timeout_s = timeout_s
        self._machine_state: dict[str, RuntimeBodyState | None] = {}

    async def _ensure_machine_ready(
        self, machine: str, wire_version: int
    ) -> tuple[str | None, RuntimeBodyState | None]:
        ops_url = self._machine_urls.get(machine)
        if not ops_url:
            self._machine_state[machine] = RuntimeBodyState.OFFLINE
            return None, RuntimeBodyState.OFFLINE
        if machine in self._machine_state:
            return ops_url, self._machine_state[machine]
        try:
            async with asyncio.timeout(self._timeout_s):
                capability = await self._rpc.dispatch_to_url(
                    machine,
                    "status_probe",
                    {RECORD_BODY_CAPABILITY: True},
                    ops_url=ops_url,
                    timeout_s=self._timeout_s,
                    retries=0,
                )
        except TimeoutError:
            self._machine_state[machine] = RuntimeBodyState.TIMEOUT
            return ops_url, RuntimeBodyState.TIMEOUT
        except (ClusterOpUnreachable, ClusterOpFailed):
            self._machine_state[machine] = RuntimeBodyState.OFFLINE
            return ops_url, RuntimeBodyState.OFFLINE
        versions = capability.get(RECORD_BODY_CAPABILITY)
        if not is_object_list(versions) or not any(
            type(version) is int and version == wire_version for version in versions
        ):
            self._machine_state[machine] = RuntimeBodyState.REVISION_PENDING
            return ops_url, RuntimeBodyState.REVISION_PENDING
        self._machine_state[machine] = None
        return ops_url, None

    async def __call__(
        self,
        binding: reader.RecordBinding,
        rows: list[reader.EventRow],
        mode: UserDeliveryMode,
    ) -> dict[int, ResolvedTimelineBody]:
        batch = binding.batch(rows)
        ops_url, failure_state = await self._ensure_machine_ready(
            binding.machine, batch.wire_version
        )
        if failure_state is not None or not ops_url:
            fallback = RecordBodyBatchResult.from_batch(
                batch, failure_state or RuntimeBodyState.OFFLINE
            )
            return {int(body.seq): body for body in fallback.bodies}
        payload = HarnessTimelineReadRequest(
            agent_id=batch.agent_id,
            harness=batch.harness,
            limit=len(batch.locators),
            explicit_visibility=mode.value == "prefix",
            delivery_mode=mode.value,
            body_batch=batch,
        )
        try:
            async with asyncio.timeout(self._timeout_s):
                raw = await self._rpc.dispatch_to_url(
                    binding.machine,
                    "harness_timeline_read",
                    payload.wire_payload(),
                    ops_url=ops_url,
                    timeout_s=self._timeout_s,
                    retries=0,
                )
        except TimeoutError:
            fallback = RecordBodyBatchResult.from_batch(batch, RuntimeBodyState.TIMEOUT)
            return {int(body.seq): body for body in fallback.bodies}
        except (ClusterOpUnreachable, ClusterOpFailed):
            fallback = RecordBodyBatchResult.from_batch(batch, RuntimeBodyState.OFFLINE)
            return {int(body.seq): body for body in fallback.bodies}
        result = RecordBodyBatchResult.model_validate(raw)
        return {int(body.seq): body for body in result.bodies}


def _default_native_reader(
    conn: psycopg.Connection[DictRow], batch: NativeBodyBatch
) -> tuple[ResolvedTimelineBody, ...]:
    return read_native_body_batch(
        conn,
        batch,
        verify_manifest=reader.native_manifest_visible,
        inputs=TimestampPolicy.off(),
    )


def _chunks(rows: list[reader.EventRow]) -> list[list[reader.EventRow]]:
    return [rows[i : i + MAX_BODY_BATCH] for i in range(0, len(rows), MAX_BODY_BATCH)]


def _read_native_groups(
    dsn: str,
    native_groups: Mapping[tuple[int, int, str, int], list[reader.EventRow]],
    native_reader: NativeBodyReader,
) -> dict[int, ResolvedTimelineBody]:
    out: dict[int, ResolvedTimelineBody] = {}
    with psycopg.Connection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        for (aid, epoch, ckpt_id, end_pos), group in native_groups.items():
            for chunk in _chunks(group):
                batch = NativeBodyBatch(
                    agent_id=aid,
                    epoch=epoch,
                    checkpoint_id=ckpt_id,
                    floor=0,
                    sealed_end=end_pos,
                    locators=tuple(row.native_locator() for row in chunk),
                )
                for body in native_reader(conn, batch):
                    out[int(body.seq)] = body
    return out


async def _resolve_selected_bodies(
    dsn: str,
    rows: Sequence[reader.EventRow],
    bindings: Mapping[UUID, reader.RecordBinding],
    mode: UserDeliveryMode,
    *,
    native_reader: NativeBodyReader,
    external_fetcher: ExternalBodyFetcher | None,
) -> dict[int, ResolvedTimelineBody]:
    native_groups: dict[tuple[int, int, str, int], list[reader.EventRow]] = defaultdict(list)
    external_groups: dict[UUID, list[reader.EventRow]] = defaultdict(list)
    for row in rows:
        if row.checkpoint_id is not None and row.end_pos is not None:
            native_groups[(row.agent_id, row.epoch, row.checkpoint_id, row.end_pos)].append(row)
        elif row.binding_id is not None and row.binding_id in bindings:
            external_groups[row.binding_id].append(row)

    resolved: dict[int, ResolvedTimelineBody] = {}
    if native_groups:
        resolved.update(
            await asyncio.to_thread(_read_native_groups, dsn, native_groups, native_reader)
        )

    for binding_id, group in external_groups.items():
        binding = bindings[binding_id]
        for chunk in _chunks(group):
            if external_fetcher is None:
                fallback = RecordBodyBatchResult.from_batch(
                    binding.batch(chunk), RuntimeBodyState.OFFLINE
                )
                resolved.update({int(body.seq): body for body in fallback.bodies})
            else:
                resolved.update(await external_fetcher(binding, chunk, mode))
    return resolved


def _load_all_events(
    conn: psycopg.Connection, agent_id: int, *, after_floor: int, last_seq: int
) -> list[reader.EventRow]:
    with conn.cursor(row_factory=class_row(reader.EventRow)) as cur:
        _ = cur.execute(
            """
            SELECT agent_id, seq, epoch, context_id, kind, source_key, turn_id, block_id,
                   provenance, quote_eligible, started_at, ended_at, binding_id, checkpoint_id,
                   start_pos, end_pos, block_pos, anchor_digest, fact_ref, fact_code,
                   related_key, member_from, member_to
            FROM agent_runtime_events
            WHERE agent_id = %s AND seq > %s AND seq <= %s
            ORDER BY seq ASC
            """,
            (agent_id, after_floor, last_seq),
        )
        return cur.fetchall()


def _load_agent_snapshot(
    dsn: str, agent_id: int
) -> (
    tuple[
        list[reader.EventRow],
        dict[UUID, reader.RecordBinding],
        dict[int, datetime],
        UserDeliveryMode,
    ]
    | None
):
    with psycopg.connect(dsn, autocommit=True) as conn:
        stream = reader.active_stream(conn, agent_id)
        if stream is None or stream.last_seq <= stream.retention_floor:
            return None
        mode = delivery_mode(conn, agent_id, UserDeliveryMode.PREFIX)
        rows = _load_all_events(
            conn, agent_id, after_floor=stream.retention_floor, last_seq=stream.last_seq
        )
        bindings = reader.record_bindings(conn, rows)
        epoch_rows = query_all(
            conn,
            _EpochStartRow,
            "SELECT seq, started_at FROM agent_harness_epochs WHERE agent_id = %s",
            (agent_id,),
        )
        epoch_starts = {ep.seq: normalize_db_ts(ep.started_at) for ep in epoch_rows}
    return rows, bindings, epoch_starts, mode


async def backfill_agent(
    dsn: str,
    agent_id: int,
    *,
    dry_run: bool = False,
    force: bool = False,
    native_reader: NativeBodyReader = _default_native_reader,
    external_fetcher: ExternalBodyFetcher | None = None,
) -> AgentBackfillOutcome:
    snapshot = await asyncio.to_thread(_load_agent_snapshot, dsn, agent_id)
    if snapshot is None:
        return AgentBackfillOutcome(
            agent_id=agent_id,
            total_rows=0,
            updated_rows=0,
            unchanged_rows=0,
            skipped_timed=0,
            unresolved_rows=0,
        )
    rows, bindings, epoch_starts, mode = snapshot
    selected_turns, selected_orphans, selected_body_rows, skipped = select_work(rows, force=force)
    resolved = await _resolve_selected_bodies(
        dsn,
        selected_body_rows,
        bindings,
        mode,
        native_reader=native_reader,
        external_fetcher=external_fetcher,
    )
    desired, unresolved, reasons, date_reasons = derive_agent_desired_times(
        rows, selected_turns, selected_orphans, resolved, epoch_starts
    )
    to_write, unchanged = diff_time_updates(agent_id, rows, desired)

    if to_write and not dry_run:
        async with (
            await psycopg.AsyncConnection.connect(dsn) as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.executemany(
                """
                UPDATE agent_runtime_events
                SET started_at = %s, ended_at = %s
                WHERE agent_id = %s AND seq = %s
                """,
                to_write,
            )

    return AgentBackfillOutcome(
        agent_id=agent_id,
        total_rows=len(rows),
        updated_rows=len(to_write),
        unchanged_rows=unchanged,
        skipped_timed=skipped,
        unresolved_rows=unresolved,
        unresolved_reasons=dict(sorted(reasons.items())),
        unresolved_by_date_reason=dict(sorted(date_reasons.items())),
    )


async def _select_active_agent_ids(dsn: str, agent_ids: Sequence[int]) -> list[int]:
    if agent_ids:
        return list(dict.fromkeys(agent_ids))
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        rows = await aquery_all(
            conn,
            IdRow,
            "SELECT agent_id AS id FROM agent_runtime_streams WHERE active = TRUE ORDER BY agent_id",
        )
    return [row.id for row in rows]


async def backfill_all(
    dsn: str,
    *,
    agent_ids: Sequence[int] = (),
    dry_run: bool = False,
    force: bool = False,
    native_reader: NativeBodyReader = _default_native_reader,
    external_fetcher: ExternalBodyFetcher | None = None,
) -> BackfillSummary:
    targets = await _select_active_agent_ids(dsn, agent_ids)
    outcomes = [
        await backfill_agent(
            dsn,
            aid,
            dry_run=dry_run,
            force=force,
            native_reader=native_reader,
            external_fetcher=external_fetcher,
        )
        for aid in targets
    ]
    unresolved_agents = tuple(
        BackfillUnresolvedDetail(
            agent_id=o.agent_id,
            unresolved_rows=o.unresolved_rows,
            reasons=o.unresolved_reasons,
            by_date_reason=o.unresolved_by_date_reason,
        )
        for o in outcomes
        if o.unresolved_rows > 0
    )
    return BackfillSummary(
        agents_scanned=len(outcomes),
        agents_updated=sum(1 for o in outcomes if o.updated_rows > 0),
        updated_rows=sum(o.updated_rows for o in outcomes),
        unchanged_rows=sum(o.unchanged_rows for o in outcomes),
        skipped_timed=sum(o.skipped_timed for o in outcomes),
        unresolved_rows=sum(o.unresolved_rows for o in outcomes),
        unresolved_agents=unresolved_agents,
        outcomes=tuple(outcomes),
    )


class _Args(argparse.Namespace):
    agent_id: list[int]
    dsn: str | None
    dry_run: bool
    force: bool
    timeout: float
    no_rpc: bool


def _parse_args(argv: Sequence[str]) -> _Args:
    parser = argparse.ArgumentParser(
        description=(
            "One-time idempotent backfill of agent_runtime_events.started_at/ended_at "
            "from native checkpoints and cross-machine external record bodies."
        )
    )
    _ = parser.add_argument(
        "--agent-id",
        type=int,
        action="append",
        default=[],
        help="Target specific agent id(s) (repeatable; defaults to all active runtime streams).",
    )
    _ = parser.add_argument(
        "--dsn", type=str, default=None, help="PostgreSQL DSN (defaults to MEIVA_DB_URL)."
    )
    _ = parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute derived timestamps and report counts without writing to PostgreSQL.",
    )
    _ = parser.add_argument(
        "--force",
        action="store_true",
        help="Recompute timestamps even for turns that already have non-null timestamps.",
    )
    _ = parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Per-RPC timeout in seconds when reading external record bodies (default: 15.0).",
    )
    _ = parser.add_argument(
        "--no-rpc",
        action="store_true",
        help="Do not dispatch cross-machine RPC for external records (mark external rows offline).",
    )
    args = _Args()
    _ = parser.parse_args(argv, namespace=args)
    return args


def _format_unresolved_lines(summary: BackfillSummary) -> list[str]:
    if not summary.unresolved_agents:
        return []
    lines: list[str] = []
    by_date: dict[str, int] = defaultdict(int)
    by_reason: dict[str, int] = defaultdict(int)
    for item in summary.unresolved_agents:
        for (date_bucket, reason), count in sorted(item.by_date_reason.items()):
            lines.append(
                f"unresolved_item agent={item.agent_id} date={date_bucket} "
                f"reason={reason} count={count}"
            )
            by_date[date_bucket] += count
            by_reason[reason] += count
    agents_str = ",".join(
        f"{item.agent_id}({item.unresolved_rows})" for item in summary.unresolved_agents
    )
    dates_str = ",".join(f"{d}:{c}" for d, c in sorted(by_date.items()))
    reasons_str = ",".join(f"{r}:{c}" for r, c in sorted(by_reason.items()))
    lines.append(
        f"unresolved_summary rows={summary.unresolved_rows} "
        f"agents_count={len(summary.unresolved_agents)} agents=[{agents_str}] "
        f"dates=[{dates_str}] reasons=[{reasons_str}]"
    )
    return lines


def _format_summary(summary: BackfillSummary, *, dry_run: bool) -> list[str]:
    lines: list[str] = []
    mode = "dry-run" if dry_run else "commit"
    for outcome in summary.outcomes:
        if outcome.updated_rows > 0 or outcome.unresolved_rows > 0:
            reason_str = ",".join(
                f"{key}:{count}" for key, count in outcome.unresolved_reasons.items()
            )
            lines.append(
                f"agent={outcome.agent_id} total={outcome.total_rows} "
                f"updated={outcome.updated_rows} unchanged={outcome.unchanged_rows} "
                f"skipped={outcome.skipped_timed} unresolved={outcome.unresolved_rows}"
                + (f" reasons={reason_str}" if reason_str else "")
            )
    lines.extend(_format_unresolved_lines(summary))
    lines.append(
        f"summary mode={mode} agents_scanned={summary.agents_scanned} "
        f"agents_updated={summary.agents_updated} updated_rows={summary.updated_rows} "
        f"unchanged_rows={summary.unchanged_rows} skipped={summary.skipped_timed} "
        f"unresolved_rows={summary.unresolved_rows}"
    )
    return lines


def _load_machine_urls(dsn: str) -> dict[str, str]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        rows = query_all(
            conn,
            _MachineUrlRow,
            "SELECT name, gateway_url FROM machines WHERE gateway_url IS NOT NULL",
        )
    return {row.name: row.gateway_url for row in rows if row.gateway_url}


def main(argv: Sequence[str], *, environ: Mapping[str, str]) -> int:
    args = _parse_args(argv)
    dsn = args.dsn or environ.get("MEIVA_DB_URL")
    if not dsn:
        raise ValueError("Pass --dsn or set MEIVA_DB_URL before running backfill")
    external_fetcher: ExternalBodyFetcher | None = None
    if not args.no_rpc:
        config = ConfigBoot()
        config.boot()
        rpc = RpcClient.from_boot(config, timers=SYSTEM_TIMERS, rng=secrets.SystemRandom())
        machine_urls = _load_machine_urls(dsn)
        external_fetcher = ClusterExternalBodyFetcher(rpc, machine_urls, timeout_s=args.timeout)
    summary = asyncio.run(
        backfill_all(
            dsn,
            agent_ids=args.agent_id,
            dry_run=args.dry_run,
            force=args.force,
            external_fetcher=external_fetcher,
        )
    )
    for line in _format_summary(summary, dry_run=args.dry_run):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], environ=dict(os.environ)))
