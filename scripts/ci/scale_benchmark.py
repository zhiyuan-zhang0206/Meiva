#!/usr/bin/env python3
"""Tier-2 scale and mesh-messaging benchmark for Meiva's Host delivery and roster kernels.

Runs in an isolated temporary ``MEIVA_HOME`` with real SQLite (``host.db`` + ``N`` ``agent.db``),
real ``DeliveryService`` + ``write_projection``, and a lightweight fake harness session (zero
subprocess CLIs, zero paid API calls). Note: ``agent.db`` schema v7 replaced
``host_projection_gaps`` with ``timeline_items WHERE source = 'projection_gap'``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import resource
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncGenerator, Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextUsage,
    InputInContext,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.db.sqlite.schema import DEFAULT_POOL_MAX_CONNECTIONS
from base.host.boundary.untyped import object_of
from base.lm.harness.cancel import CancelReport, unobserved_cancel
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import BackgroundWork
from base.paths import agent_workspace_path
from mmhr.agent_host.invocation.host_local import (
    CommitGate,
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from mmhr.agent_host.invocation.host_runtime.config import AgentConfig
from mmhr.agent_host.invocation.host_runtime.host_local_api import (
    HostLocalAPI,
    roster_rows,
)
from mmhr.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from mmhr.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from mmhr.agent_host.invocation.host_runtime.routes import user_worker_identities
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_session import (
    RecordDrain,
    Terminal,
)
from mmhr.agent_host.invocation.host_runtime.serve.queue_workers import QueueWake
from mmhr.agent_host.invocation.host_runtime.user_views.agent_label import (
    birth_displays,
    birth_labels,
)
from mmhr.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
)
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    TurnEvidencePlan,
    write_projection,
)
from mmhr.domain.inbox.host_write import (
    DeliveryResult,
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.storage.schemas.agent import AGENT_DB
from scripts.ci.scale_benchmark_report import (
    FULL_PROFILE,
    QUICK_PROFILE,
    BenchmarkReport,
    LatencySummary,
    MeshInvariants,
    MeshReport,
    RosterPoint,
    RosterReport,
    ScaleProfile,
    check_invariants,
    check_ratio,
    check_steer_coverage,
    percentile_ms,
    render_markdown,
)

_BASE_TIME = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_SQLITE_TIMEOUT_S = 5.0
# How long a first turn waits for its paired steer; shorter than the wait for all messages, so a
# steer that never lands ends in a report. Reaching it leaves the steer path untested,
# which `check_steer_coverage` reports.
_STEER_HOLD_S = 20.0


def _agent_uuid(offset: int, index: int) -> UUID:
    return UUID(int=offset + index)


def _current_rss_mb() -> float | None:
    proc_status = Path("/proc/self/status")
    if proc_status.exists():
        try:
            with proc_status.open(encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024.0
        except OSError:
            return None
    if sys.platform == "darwin":
        try:
            raw = subprocess.check_output(  # noqa: S603
                ["ps", "-o", "rss=", "-p", str(os.getpid())], text=True, timeout=5
            ).strip()
            return int(raw) / 1024.0 if raw else None
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
    return None


def _peak_rss_mb() -> float:
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return raw / ((1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0)


def _open_fd_count() -> int | None:
    for candidate in (Path("/proc/self/fd"), Path("/dev/fd")):
        if candidate.is_dir():
            try:
                return max(0, sum(1 for _ in candidate.iterdir()) - 1)
            except OSError:
                continue
    return None


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


async def _unused_apply(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("benchmark roster reads must stay read-only")


async def _no_schedule(_agents: Sequence[UUID]) -> dict[UUID, tuple[()]]:
    return {}


@dataclass(slots=True)
class _BenchStats:
    send_ns: dict[str, int] = field(default_factory=dict)
    settled_ns: dict[str, int] = field(default_factory=dict)
    delivered_keys: list[str] = field(default_factory=list)
    steers_attempted: int = 0
    steers_accepted: int = 0
    sqlite_busy_count: int = 0
    all_settled: asyncio.Event = field(default_factory=asyncio.Event)
    expected_count: int = 0

    def record_settled(self, op_keys: Sequence[str], now_ns: int) -> None:
        for key in op_keys:
            self.delivered_keys.append(key)
            if key not in self.settled_ns:
                self.settled_ns[key] = now_ns
        if len(self.settled_ns) >= self.expected_count:
            self.all_settled.set()


class _BenchmarkSession:
    harness = "codex"
    generation = 1

    def __init__(
        self, agent: UUID, turn_delay_s: float, stats: _BenchStats, *, hold_for_steer: bool
    ) -> None:
        self._agent = agent
        self._turn_delay_s = turn_delay_s
        self._stats = stats
        self._stream: asyncio.Queue[ArpEvent | None] = asyncio.Queue()
        self._seq = 0
        self._active_turn: str | None = None
        self._accepting_steer = False
        self.turn_started = asyncio.Event()
        # A steer reaches the session only after several durable commits, which take longer than
        # `turn_delay_s` once many agents commit at once.
        self._steer_landed = asyncio.Event()
        if not hold_for_steer:
            self._steer_landed.set()
        self._tasks: list[asyncio.Task[None]] = []
        self.session_id = f"bench-{agent.hex[:12]}"

    async def start(self, *, resume: str | None = None) -> None:
        del resume

    async def events(self) -> AsyncGenerator[ArpEvent, None]:
        while (event := await self._stream.get()) is not None:
            yield event

    async def close(self, *, reason: str = "closed") -> None:
        del reason
        for task in self._tasks:
            _ = task.cancel()
        if self._tasks:
            _ = await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._stream.put_nowait(None)

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        self._seq += 1
        turn_id = f"turn-{self._agent.hex[:8]}-{self._seq}"
        keys = tuple(entry.key for entry in inputs)
        self._active_turn, self._accepting_steer = turn_id, True
        self.turn_started.set()
        self._stream.put_nowait(TurnStarted(turn_id, TurnOrigin.INPUT, keys, self.generation))
        self._tasks.append(asyncio.create_task(self._complete_later(turn_id)))

    async def _complete_later(self, turn_id: str) -> None:
        await asyncio.sleep(self._turn_delay_s)
        with suppress(TimeoutError):
            async with asyncio.timeout(_STEER_HOLD_S):
                _ = await self._steer_landed.wait()
        self._steer_landed.set()
        if self._active_turn == turn_id:
            self._accepting_steer, self._active_turn = False, None
        self._stream.put_nowait(
            TurnCompleted(
                turn_id,
                self.session_id,
                "ack",
                "success",
                is_error=False,
                interrupted=False,
                stop_reason="end_turn",
                num_turns=1,
                duration_ms=max(1, int(self._turn_delay_s * 1000)),
                usage=Usage(),
                cost_usd=None,
                cumulative_cost_usd=None,
                permission_denials=(),
                generation=self.generation,
            )
        )

    async def steer(self, command: SteerCommand) -> bool:
        self._stats.steers_attempted += 1
        if not self._accepting_steer or self._active_turn != command.turn_id:
            return False
        self._stats.steers_accepted += 1
        self._steer_landed.set()
        self._stream.put_nowait(InputInContext(command.input.key, command.turn_id, self.generation))
        return True

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        return unobserved_cancel(turn_id=turn_id)

    async def compact(self) -> None:
        return None

    def context_usage(self) -> ContextUsage | None:
        return None

    def background_work(self) -> BackgroundWork:
        return BackgroundWork()


def _retry_sqlite_busy[T](stats: _BenchStats, op: Callable[[], T]) -> T:
    for attempt in range(5):
        try:
            return op()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            stats.sqlite_busy_count += 1
            if attempt == 4:
                raise
            time.sleep(0.01 * (attempt + 1))
    raise AssertionError("unreachable")


class _BenchmarkDriver:
    def __init__(
        self,
        writes: HostLocalWrites,
        stats: _BenchStats,
        *,
        turn_delay_s: float,
        steer_receivers: frozenset[UUID],
        now_fn: Callable[[], datetime],
    ) -> None:
        self._steer_receivers = steer_receivers
        self._writes, self._stats, self._turn_delay_s, self._now = (
            writes,
            stats,
            turn_delay_s,
            now_fn,
        )
        self.sessions: dict[UUID, _BenchmarkSession] = {}

    async def startup(self, agent: UUID) -> frozenset[int]:
        del agent
        return frozenset()

    async def decide(self, agent: UUID, undecided: frozenset[int]) -> RecordDrain:
        del agent
        return RecordDrain(frozenset(), undecided=undecided)

    async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
        del agent, publishing
        return False

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        del first
        session = _BenchmarkSession(
            agent,
            self._turn_delay_s,
            self._stats,
            hold_for_steer=agent in self._steer_receivers,
        )
        self.sessions[agent] = session
        await session.start()
        return session

    def session_identity(self, session: HarnessSession) -> str:
        return session.session_id if isinstance(session, _BenchmarkSession) else "unknown"

    async def broken_by_update(self, session: HarnessSession) -> bool:
        del session
        return False

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        del agent, session
        return HarnessInput.of(batch.key, "\n".join(fact.content for fact in batch.members))

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        del session, key

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        del agent, session, event
        return False

    def _commit_projection(
        self, agent: UUID, session_id: str, turn_id: str, op_keys: tuple[str, ...], now: datetime
    ) -> None:
        obs = TurnObservation(
            ProjectedTurnResult(harness="codex", session_id=session_id, provider_turn_id=turn_id),
            ProjectedTurnStatus.COMPLETED,
            op_keys,
        )
        evidence = TurnEvidencePlan((), has_reply=True, reply_mode="naive", reply_text="ack")

        def _write() -> None:
            with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
                _ = write_projection(conn, obs, evidence, now=now)

        _retry_sqlite_busy(self._stats, _write)

    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        del writer_alive
        if terminal is None or not isinstance(terminal.event, TurnCompleted):
            return RecordDrain(frozenset())
        matched = [batch for batch in submitted if batch.key in terminal.keys]
        if not matched:
            return RecordDrain(frozenset())
        op_keys = tuple(fact.receipt.inbox_operation_id for b in matched for fact in b.members)
        inbox_ids = frozenset(fact.receipt.inbox_id for b in matched for fact in b.members)
        await asyncio.to_thread(
            self._commit_projection,
            agent,
            self.session_identity(session),
            terminal.event.turn_id,
            op_keys,
            self._now(),
        )
        self._stats.record_settled(op_keys, time.monotonic_ns())
        return RecordDrain(inbox_ids)

    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        del agent, session, keys

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        del agent
        await session.close(reason=reason)

    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool:
        _ = await session.interrupt(turn_id=turn_id)
        return True

    async def kill_harness(self, agent: UUID) -> None:
        del agent


def _setup_host_dbs(
    home: Path,
    agent_ids: Sequence[UUID],
    *,
    visible_count: int,
    cluster_id: str,
    write_pool_max_connections: int = DEFAULT_POOL_MAX_CONNECTIONS,
) -> tuple[HostLocalNode, HostRegistry, dict[UUID, Harness]]:
    resolved = home.resolve()
    agents_dir = resolved / "state" / "agents"
    agents_dir.mkdir(parents=True)
    darwin = sys.platform == "darwin"
    registry = HostRegistry(resolved, meiva_home=resolved, darwin=darwin, now=lambda: _BASE_TIME)
    registry.seed(source_sha256="c" * 64)
    registry.load()
    agents: dict[UUID, Harness] = {}
    roots = list(agent_ids[:visible_count])
    with registry.write() as conn:
        for idx, uid in enumerate(agent_ids):
            is_visible = idx < visible_count
            agent_workspace_path(resolved, uid).mkdir(parents=True)
            cfg = AgentConfig(
                agent=uid,
                harness=Harness.CODEX,
                runner=Runner.HOST,
                label=f"bench-agent-{idx}",
                display_to_user=is_visible,
                parent=None if is_visible else roots[idx % len(roots)],
                activate=True,
            )
            registry.register_in(conn, cfg)
            agents[uid] = cfg.harness
            db_dir = agents_dir / str(uid)
            db_dir.mkdir(parents=True, exist_ok=True)
            AGENT_DB.ensure(db_dir / "agent.db", darwin=darwin, timeout_s=_SQLITE_TIMEOUT_S)
    node = HostLocalNode(
        agents_dir,
        resolved / "state" / "host.db",
        cluster_id,
        frozenset({"bench-node"}),
        "bench-node",
        darwin,
        _SQLITE_TIMEOUT_S,
        CommitGate(),
        write_pool_max_connections=write_pool_max_connections,
    )
    return node, registry, agents


def _accept_with_busy_count(
    writes: HostLocalWrites, request: InboundRequest, stats: _BenchStats
) -> DeliveryResult:
    return _retry_sqlite_busy(stats, lambda: writes.accept(request))


def _count_scalar(cursor: sqlite3.Cursor) -> int:
    value = object_of(cursor.fetchone)
    match value:
        case (int() as count,):
            return count
        case _:
            raise ValueError(f"Expected single integer SQLite row, got {value!r}")


def _verify_sqlite_invariants(
    writes: HostLocalWrites, agent_ids: Sequence[UUID]
) -> tuple[int, int, int]:
    inbox_rows = projected_rows = gap_rows = 0
    for uid in agent_ids:
        with writes.read_agent(uid) as conn:
            inbox_rows += _count_scalar(
                conn.execute("SELECT COUNT(*) FROM host_inbox WHERE kind = 'peer'")
            )
            projected_rows += _count_scalar(
                conn.execute("SELECT COUNT(*) FROM host_projected_turn_inputs")
            )
            gap_rows += _count_scalar(
                conn.execute("SELECT COUNT(*) FROM timeline_items WHERE source = 'projection_gap'")
            )
    return inbox_rows, projected_rows, gap_rows


async def _send_peer_msg(
    writes: HostLocalWrites,
    stats: _BenchStats,
    sender: UUID,
    receiver: UUID,
    op_key: str,
    text: str,
) -> InboundRequest:
    req = InboundRequest(
        receiver,
        OriginPrincipal(f"agent:{sender}"),
        OperationKey(op_key),
        InboxKind.PEER,
        text,
        delivery=InboxDelivery.STEER,
    )
    t0 = time.monotonic_ns()
    res = await asyncio.to_thread(_accept_with_busy_count, writes, req, stats)
    if not res.inserted:
        raise RuntimeError(f"Unique message {op_key} was unexpectedly deduplicated")
    stats.send_ns[res.receipt.inbox_operation_id] = t0
    return req


async def _seed_and_steer(
    writes: HostLocalWrites,
    service: DeliveryService,
    idx: int,
    seed_sender: UUID,
    steer_sender: UUID,
    receiver: UUID,
    stats: _BenchStats,
) -> tuple[InboundRequest, InboundRequest]:
    seed = await _send_peer_msg(
        writes, stats, seed_sender, receiver, f"bench-msg-{idx:05d}", f"msg {idx}"
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not service.busy(receiver):
        await asyncio.sleep(0.002)
    steer = await _send_peer_msg(
        writes, stats, steer_sender, receiver, f"bench-steer-{idx:05d}", f"steer {idx}"
    )
    return seed, steer


async def _dispatch_mesh_workload(
    writes: HostLocalWrites,
    service: DeliveryService,
    agent_ids: Sequence[UUID],
    profile: ScaleProfile,
    stats: _BenchStats,
) -> int:
    accepted: list[InboundRequest] = []
    count, span = len(agent_ids), max(1, len(agent_ids) - 1)
    # Pair each seed turn with a live steer once DeliveryService marks that receiver busy.
    pairs = await asyncio.gather(
        *(
            _seed_and_steer(
                writes,
                service,
                idx,
                agent_ids[(idx + 1) % count],
                agent_ids[(idx + 3) % count],
                agent_ids[idx % count],
                stats,
            )
            for idx in range(profile.concurrent_steers)
        )
    )
    for seed, steer in pairs:
        accepted.extend((seed, steer))
    # Dispatch remaining mesh traffic in bounded concurrent waves.
    for start in range(profile.concurrent_steers, profile.mesh_messages, 25):
        stop = min(start + 25, profile.mesh_messages)
        accepted.extend(
            await asyncio.gather(
                *(
                    _send_peer_msg(
                        writes,
                        stats,
                        agent_ids[idx % count],
                        agent_ids[(idx + 1 + ((idx * 7) % span)) % count],
                        f"bench-msg-{idx:05d}",
                        f"msg {idx}",
                    )
                    for idx in range(start, stop)
                )
            )
        )
    dups = await asyncio.gather(
        *(
            asyncio.to_thread(_accept_with_busy_count, writes, req, stats)
            for req in accepted[: profile.duplicate_retries]
        )
    )
    return sum(1 for res in dups if not res.inserted)


def _build_mesh_report(
    profile: ScaleProfile,
    stats: _BenchStats,
    elapsed_s: float,
    deduped: int,
    sqlite_counts: tuple[int, int, int],
    rss_phases: dict[str, float | None],
    fd_phases: dict[str, int | None],
) -> MeshReport:
    total = profile.mesh_messages + profile.concurrent_steers
    lat_ms = [
        (stats.settled_ns[k] - t0) / 1_000_000.0
        for k, t0 in stats.send_ns.items()
        if k in stats.settled_ns
    ]
    unique_delivered = len(set(stats.delivered_keys))
    booted, complete = rss_phases["agents_booted"], rss_phases["mesh_complete"]
    rss_per_msg = (
        round((complete - booted) * 1024.0 / total, 3)
        if booted is not None and complete is not None
        else None
    )
    base_fd, shut_fd = fd_phases["baseline"], fd_phases["post_shutdown"]
    return MeshReport(
        agents=profile.mesh_agents,
        write_pool_max_connections=profile.write_pool_max_connections,
        messages_unique=total,
        messages_mesh=profile.mesh_messages,
        concurrent_steers_sent=profile.concurrent_steers,
        steers_attempted=stats.steers_attempted,
        steers_accepted_live=stats.steers_accepted,
        duplicate_retries_sent=profile.duplicate_retries,
        duplicates_deduped=deduped,
        wall_seconds=round(elapsed_s, 3),
        throughput_msgs_per_s=round(total / max(elapsed_s, 1e-6), 2),
        rss_mb={k: round(v, 2) if v is not None else None for k, v in rss_phases.items()},
        peak_rss_mb=round(_peak_rss_mb(), 2),
        rss_delta_per_msg_kib=rss_per_msg,
        fd_count=fd_phases,
        fd_delta_after_shutdown=(
            shut_fd - base_fd if base_fd is not None and shut_fd is not None else None
        ),
        sqlite_busy_count=stats.sqlite_busy_count,
        latency_ms=LatencySummary(
            round(percentile_ms(lat_ms, 50.0), 2),
            round(percentile_ms(lat_ms, 95.0), 2),
            round(percentile_ms(lat_ms, 99.0), 2),
            round(max(lat_ms, default=0.0), 2),
        ),
        invariants=MeshInvariants(
            total,
            sqlite_counts[0],
            sqlite_counts[1],
            len(stats.delivered_keys),
            total - unique_delivered,
            len(stats.delivered_keys) - unique_delivered,
            sqlite_counts[2],
            profile.duplicate_retries - deduped,
        ),
    )


async def run_mesh_benchmark(profile: ScaleProfile) -> MeshReport:
    """Run Curve A: N-agent mesh messaging with duplicate op-keys and concurrent steers."""
    agent_ids = [
        _agent_uuid(0x0191_0000_0000_7000_8000_0000_0000_0000, i + 1)
        for i in range(profile.mesh_agents)
    ]
    total = profile.mesh_messages + profile.concurrent_steers
    stats, clock = _BenchStats(expected_count=total), system_clock()
    rss_phases: dict[str, float | None] = {"baseline": _current_rss_mb()}
    fd_phases: dict[str, int | None] = {"baseline": _open_fd_count()}
    with tempfile.TemporaryDirectory(prefix="meiva-scale-mesh-") as tmp_dir:
        node, _registry, _agents = _setup_host_dbs(
            Path(tmp_dir),
            agent_ids,
            visible_count=max(1, min(10, profile.mesh_agents)),
            cluster_id="scale-mesh",
            write_pool_max_connections=profile.write_pool_max_connections,
        )
        waker = QueueWake(asyncio.get_running_loop())
        writes = HostLocalWrites(node, lambda _p, _a: True, waker)
        driver = _BenchmarkDriver(
            writes,
            stats,
            turn_delay_s=profile.turn_delay_s,
            steer_receivers=frozenset(agent_ids[: profile.concurrent_steers]),
            now_fn=clock.now,
        )
        turn_counter = 0

        def mint_selection() -> str:
            nonlocal turn_counter
            turn_counter += 1
            return f"sel-{turn_counter}"

        service = DeliveryService(writes, clock, driver, mint_selection=mint_selection)
        stop_event = asyncio.Event()
        lanes = [
            asyncio.create_task(service.run_inbox(uid, waker.register(uid), stop_event))
            for uid in agent_ids
        ]
        await asyncio.sleep(0.05)
        rss_phases["agents_booted"], fd_phases["agents_booted"] = (
            _current_rss_mb(),
            _open_fd_count(),
        )
        started = time.monotonic()
        deduped = await _dispatch_mesh_workload(writes, service, agent_ids, profile, stats)
        _ = await asyncio.wait_for(stats.all_settled.wait(), timeout=max(30.0, total * 0.15))
        elapsed_s = time.monotonic() - started
        rss_phases["mesh_complete"], fd_phases["mesh_complete"] = (
            _current_rss_mb(),
            _open_fd_count(),
        )
        sqlite_counts = _verify_sqlite_invariants(writes, agent_ids)
        stop_event.set()
        waker.stop()
        _ = await asyncio.gather(*lanes, return_exceptions=False)
        writes.close()
    rss_phases["post_shutdown"], fd_phases["post_shutdown"] = _current_rss_mb(), _open_fd_count()
    return _build_mesh_report(
        profile, stats, elapsed_s, deduped, sqlite_counts, rss_phases, fd_phases
    )


_ACTIVE_OPEN_COUNTERS: list[dict[str, int]] = []
_SQLITE_OBSERVER_READY: list[bool] = []


def _sqlite_audit_hook(event: str, args: tuple[object, ...]) -> None:
    if event != "sqlite3.connect" or not _ACTIVE_OPEN_COUNTERS or not args:
        return
    target = str(args[0])
    key = (
        "host_db"
        if "host.db" in target
        else "agent_db"
        if "agent.db" in target
        else "shells_db"
        if "shells.sqlite3" in target
        else None
    )
    if key is None:
        return
    for counter in _ACTIVE_OPEN_COUNTERS:
        counter[key] += 1


@contextmanager
def _counting_schema_reads() -> Generator[dict[str, int]]:
    if not _SQLITE_OBSERVER_READY:
        sys.addaudithook(_sqlite_audit_hook)
        _SQLITE_OBSERVER_READY.append(True)
    counts = {"host_db": 0, "agent_db": 0, "shells_db": 0}
    _ACTIVE_OPEN_COUNTERS.append(counts)
    try:
        yield counts
    finally:
        _ACTIVE_OPEN_COUNTERS.remove(counts)


def _measure_roster_size(total_agents: int, hidden_fraction: float) -> RosterPoint:
    visible_count = max(1, round(total_agents * (1.0 - hidden_fraction)))
    agent_ids = [
        _agent_uuid(0x0192_0000_0000_7000_8000_0000_0000_0000 + total_agents * 100_000, i + 1)
        for i in range(total_agents)
    ]
    with tempfile.TemporaryDirectory(prefix=f"meiva-scale-roster-{total_agents}-") as tmp_dir:
        home = Path(tmp_dir)
        node, registry, agents = _setup_host_dbs(
            home, agent_ids, visible_count=visible_count, cluster_id=f"scale-roster-{total_agents}"
        )
        writes = HostLocalWrites(node, lambda _p, _a: False, _NoWake())
        shells = HostShells(writes, home.resolve(), lambda: _BASE_TIME, meiva_home=home.resolve())
        shells.open()
        activity = UserActivity(
            writes=writes,
            agents=agents,
            alias_for=lambda _agent: None,
            schedule_work=_no_schedule,
            models={},
            workers=user_worker_identities(registry, agents, lambda _entry: "model-x"),
            shell_counts=shells.active_counts,
            shell_rows=shells.active_rows,
            birth_labels=birth_labels(registry.agents),
            birth_displays=birth_displays(registry.agents),
            running_turn_id=lambda _agent: None,
        )
        api = HostLocalAPI(
            writes=writes,
            apply=_unused_apply,
            local_agents=lambda: tuple(agents),
            activity=activity.read,
            activities=activity.read_many,
            records=activity.records_of,
            local_children=activity.children,
            workers=activity.workers,
            alias_for=activity.alias_for,
            read_roster_pass=activity.read_roster_pass,
        )

        async def measure() -> RosterPoint:
            with (
                writes.changes.hear_commits(writes.node.host_db.parent),
                _counting_schema_reads() as counts,
            ):
                t0 = time.perf_counter()
                snap, recs = await api.read_roster()
                cold_ms = (time.perf_counter() - t0) * 1000.0
                cold_opens = dict(counts)
                counts["host_db"] = counts["agent_db"] = counts["shells_db"] = 0
                warm_ms: list[float] = []
                for _ in range(5):
                    tw = time.perf_counter()
                    snap, recs = await api.read_roster()
                    warm_ms.append((time.perf_counter() - tw) * 1000.0)
                warm_opens = dict(counts)
            vis_bytes = len(json.dumps(roster_rows(None, (snap,))).encode("utf-8"))
            internal_bytes = len(snap.model_dump_json().encode("utf-8"))
            full_bytes = sum(
                len(json.dumps(asdict(rec), default=str).encode("utf-8")) for rec in recs.values()
            )
            return RosterPoint(
                total_agents,
                len(snap.agents),
                total_agents - len(snap.agents),
                round(cold_ms, 2),
                round(percentile_ms(warm_ms, 50.0), 2),
                cold_opens,
                warm_opens,
                vis_bytes,
                internal_bytes,
                round(vis_bytes / max(1, len(snap.agents)), 1),
                full_bytes,
                len(recs),
            )

        return asyncio.run(measure())


def run_roster_benchmark(profile: ScaleProfile) -> RosterReport:
    """Run Curve B: read_roster scaling slope across synthetic fleet sizes."""
    points = tuple(
        _measure_roster_size(size, profile.hidden_fraction) for size in profile.roster_sizes
    )
    a, b = points[0], points[-1]
    ratios = {
        "agents": check_ratio(b.total_agents, max(1, a.total_agents)),
        "cold_ms": check_ratio(b.cold_ms, a.cold_ms),
        "warm_ms_median": check_ratio(b.warm_ms_median, a.warm_ms_median),
        "internal_snapshot_bytes": check_ratio(
            b.internal_snapshot_bytes, max(1, a.internal_snapshot_bytes)
        ),
        "visible_snapshot_bytes": check_ratio(
            b.visible_snapshot_bytes, max(1, a.visible_snapshot_bytes)
        ),
        "bytes_per_visible_agent": check_ratio(
            b.bytes_per_visible_agent, max(1.0, a.bytes_per_visible_agent)
        ),
        "full_records_bytes": check_ratio(b.full_records_bytes, max(1, a.full_records_bytes)),
    }
    return RosterReport(profile.hidden_fraction, points, ratios)


def run_benchmark(profile: ScaleProfile) -> BenchmarkReport:
    mesh = asyncio.run(run_mesh_benchmark(profile))
    roster = run_roster_benchmark(profile)
    return BenchmarkReport(
        profile.name,
        sys.platform,
        sys.version.split()[0],
        mesh,
        roster,
        (*check_invariants(mesh.invariants), *check_steer_coverage(mesh)),
    )


@dataclass(frozen=True, slots=True)
class CliArgs:
    quick: bool
    write_pool_max_connections: int
    json_out: Path | None
    markdown_out: Path | None


def parse_args(argv: Sequence[str] | None = None) -> CliArgs:
    parser = argparse.ArgumentParser(description="Run Meiva scale & mesh benchmark")
    group = parser.add_mutually_exclusive_group()
    _ = group.add_argument("--quick", action="store_true", help="20-agent smoke benchmark")
    _ = group.add_argument(
        "--full", action="store_true", help="100-agent mesh & N=50..1000 roster (default)"
    )
    _ = parser.add_argument(
        "--write-pool-max-connections",
        type=int,
        default=DEFAULT_POOL_MAX_CONNECTIONS,
        help="Most agent.db write connections the mesh keeps open (default: the Host's, %(default)s)",
    )
    _ = parser.add_argument("--json-out", type=Path, help="Write JSON report to this path")
    _ = parser.add_argument("--markdown-out", type=Path, help="Write Markdown report to this path")
    parsed = parser.parse_args(argv)
    json_raw: object = getattr(parsed, "json_out", None)
    md_raw: object = getattr(parsed, "markdown_out", None)
    return CliArgs(
        bool(getattr(parsed, "quick", False)),
        int(getattr(parsed, "write_pool_max_connections", DEFAULT_POOL_MAX_CONNECTIONS)),
        json_raw if isinstance(json_raw, Path) else None,
        md_raw if isinstance(md_raw, Path) else None,
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    profile = replace(
        QUICK_PROFILE if args.quick else FULL_PROFILE,
        write_pool_max_connections=args.write_pool_max_connections,
    )
    report = run_benchmark(profile)
    markdown = render_markdown(report)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        _ = args.json_out.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    if args.markdown_out is not None:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        _ = args.markdown_out.write_text(markdown, encoding="utf-8")
    _ = sys.stdout.write(markdown)
    return 1 if report.failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
