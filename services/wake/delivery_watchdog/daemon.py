"""Observe stalled deliveries and retire stale inputs without dispatching work."""

import asyncio
import logging
import os
import random
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from psycopg import sql
from psycopg_pool import ConnectionPool

from base import telemetry
from base.agents.incarnation.lifecycle_commands import (
    SYSTEM_NOTICE_SOURCE,
    TRIGGER_AFTER_KILL_COMMAND,
)
from base.agents.recovery.breaker import FRESH_RECOVERY_CHAT, RECOVERY_BREAKER_CLEAR
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.configuration import clock_config_from_boot
from base.cluster.dataplane.direct_url import ClusterDirectUrl
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot, settings
from base.daemon import round_loop
from base.daemon.endpoints import ServiceEndpoint, ServiceEndpoints
from base.daemon.health import start_health_server, stop_health_server
from base.daemon.loop_health import LivenessGroup, LoopProgress
from base.daemon.shutdown import cancel_and_drain, install_graceful_shutdown
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import db_config_from_boot
from base.db.rows import count_one, query_all
from base.events.live.bus import EventBus
from base.host.exit_codes import hard_exit
from base.host.exit_codes import hard_exit as _hard_exit
from base.native_process.code_version import CodeVersion
from base.native_process.loaded_commit import LoadedCommit
from base.paths import meiva_home
from base.telemetry.pipeline_build import build_pipeline
from base.telemetry.process_logging import init_gateway_process
from ops.cluster.rpc import RpcClient
from services.pidfile import acquire_pidfile, pidfile_holds_daemon, remove_pidfile
from services.wake.delivery_watchdog.dead_letter import (
    dead_letter_stale_claimed as dead_letter_stale_claimed,
)
from services.wake.delivery_watchdog.dead_letter import (
    dead_letter_stale_pending_chats as dead_letter_stale_pending_chats,
)
from services.wake.delivery_watchdog.dead_letter import (
    dead_letter_stale_pending_resurrects as dead_letter_stale_pending_resurrects,
)
from services.wake.delivery_watchdog.dead_letter import (
    dead_letter_stale_pending_terminated as dead_letter_stale_pending_terminated,
)
from services.wake.delivery_watchdog.stranded_wake import (
    stranded_wake_round as stranded_wake_round,
)
from services.wake.delivery_watchdog.stranded_wake import (
    wake_stranded as wake_stranded,
)

_log = logging.getLogger("services.wake.delivery_watchdog.daemon")


# meiva:note
# The process's random generator, built once at its entry for the event bus's retry jitter. Jitter
# is not a secret, so it is a plain `random.Random`.
def _new_rng() -> random.Random:
    return random.Random()  # noqa: S311


def _endpoint(config: ConfigBoot, *, runtime: Path) -> ServiceEndpoint:
    runtime.mkdir(parents=True, exist_ok=True)
    return ServiceEndpoints.from_boot(config, runtime=runtime).of("delivery_watchdog")


def _pidfile(config: ConfigBoot, *, runtime: Path) -> Path:
    return _endpoint(config, runtime=runtime).pidfile


# Liveness staleness ceiling of the scan loop. It sleeps a short inter-poll
# interval and `round_loop.sleep_with_progress` beats during that wait; the ceiling
# only has to exceed one beat step, not the whole interval.
_SCAN_LIVENESS_TIMEOUT_S = 60.0
# meiva:note
# Slack over one stranded-wake round: database work, the claim statement and the
# loop's own bookkeeping around the launch RPCs.
_STRANDED_WAKE_ROUND_MARGIN_S = 60.0

_POOL_MAX_SIZE = 2


@dataclass(frozen=True)
class _StaleRow:
    id: int
    agent_id: int
    label: str | None
    age_s: float


# meiva:note
# Chat inbounds still `pending` past the threshold, as
# `(inbound_id, agent_id, agent_label, age_seconds)`, oldest first.
#
# An owner mid-turn (`running`) queues inbound legitimately: the claim's turn-end
# SELECT picks them up, so they are NOT stalls. Only a waiting owner (`idling`,
# lost wake) or a terminal one (`terminated`, delivery auto-resurrect failed)
# signals a real stall.
#
# For a terminated owner, a pending chat is only a delivery stall when it passes
# `TRIGGER_AFTER_KILL_COMMAND` — the same wake-trigger fence that `resurrect_if_terminated`
# and `stranded_wake.select_stranded` enforce. A chat queued at or before a
# `terminate` command (such as the companion message inserted by
# `insert_termination_pair(message=...)`) or left behind by an involuntary death
# is deliberately not woken and sits pending for a future life or the 24h
# dead-letter sweep.
#
# A system notification queued for a terminated owner is not a stall either: it
# is written to be read on a later life and is never woken or resurrected
# (`SYSTEM_NOTICE_SOURCE`, the same predicate the resurrect gate refuses), so it
# may sit pending until the dead-letter sweep retires it. Any other source
# (`agent:` / user) still counts — that is the delivery that actually failed.
#
# A halted owner is expected to hold its backlog. Only a chat eligible to
# retry the breaker is a delivery stall. The aggregate halt alert covers the
# breaker itself, even for agents with no pending messages.
def select_stale_pending(
    pool: ConnectionPool,
    threshold_s: float,
) -> list[tuple[int, int, str | None, float]]:
    with pool.connection() as conn:
        rows = query_all(
            conn,
            _StaleRow,
            "SELECT m.id, m.agent_id, a.label, "  # noqa: S608
            "       EXTRACT(EPOCH FROM (now() - m.created_at))::float8 AS age_s "
            "FROM inbound_messages m "
            "LEFT JOIN agents a ON a.id = m.agent_id "
            "JOIN agents_meta ON agents_meta.id = m.agent_id "
            "WHERE m.status = 'pending' AND m.kind = 'chat' "
            f"  AND (agents_meta.status = 'idling' "
            f"       OR (agents_meta.status = 'terminated' AND {TRIGGER_AFTER_KILL_COMMAND})) "
            "  AND m.created_at < now() - make_interval(secs => %s) "
            f"  AND NOT {SYSTEM_NOTICE_SOURCE} "
            f"  AND ({RECOVERY_BREAKER_CLEAR} OR ({FRESH_RECOVERY_CHAT})) "
            "ORDER BY m.created_at ASC",
            (threshold_s,),
        )
    return [(r.id, r.agent_id, r.label, r.age_s) for r in rows]


def observe_recovery_halts(pool: ConnectionPool) -> None:
    """Emit one fleet sample while recoverable halts remain after commanded stops."""
    with pool.connection() as conn:
        halted = count_one(
            conn,
            sql.SQL(
                "SELECT count(*) AS n FROM agents_meta WHERE NOT ({}) "
                "AND (status <> 'terminated' OR termination_source IS DISTINCT FROM 'user')"
            ).format(sql.SQL(RECOVERY_BREAKER_CLEAR)),
        )
    if halted:
        telemetry.emit(
            "telemetry",
            "recovery_breaker_active",
            attributes={"count": halted},
        )


def select_pending_ids(pool: ConnectionPool) -> set[int]:
    """Every currently-pending inbound id — used to prune the alert set so a
    row that left `pending` stops being remembered (and re-alerts if it ever
    comes back)."""
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM inbound_messages WHERE status = 'pending'")
        return {r[0] for r in cur.fetchall()}


def scan_once(
    pool: ConnectionPool,
    threshold_s: float,
    alerted: set[int],
) -> tuple[int, set[int]]:
    """One scan: alert each chat inbound stalled past `threshold_s` that is
    not already in `alerted`; prune `alerted` down to rows still pending.

    `alerted` is process-local notification debounce. Returns
    `(newly_alerted_count, updated_alerted_set)` — extracted from the loop so
    the once-per-row-while-stuck semantics are unit-testable without running
    the daemon.
    """
    stale = select_stale_pending(pool, threshold_s)
    newly_alerted = 0
    for inbound_id, agent_id, label, age_s in stale:
        if inbound_id not in alerted:
            _alert_stalled(inbound_id, agent_id, label, age_s)
            alerted.add(inbound_id)
            newly_alerted += 1
    pending = select_pending_ids(pool)
    alerted &= pending
    return newly_alerted, alerted


def _alert_stalled(
    inbound_id: int,
    agent_id: int,
    label: str | None,
    age_s: float,
) -> None:
    """One alert per stalled row, through the unified event alone (it feeds
    the frontend SSE stream / metrics via the event pipeline); the log line is
    the INFO local trace — the pair read as a second send in the 2026-10-03/04
    triage. An emit failure is logged, never raised."""
    _log.info(
        "[delivery] inbound %s to agent %s (%s) still pending after %.0fs — "
        "delivery stalled; pub/sub wake lost or claim not running",
        inbound_id,
        agent_id,
        label or f"#{agent_id}",
        age_s,
    )
    # ts = process clock at enqueue (emitter stamps datetime.now(UTC)) — the
    # old direct agent_events INSERT used DB now(); see services/wake/heartbeat/
    # daemon.py's W7 rewiring note for the same time-source unification.
    try:
        telemetry.emit(
            "telemetry",
            "delivery_stalled",
            level="warning",
            agent_id=agent_id,
            source="system",
            attributes={"inbound_id": inbound_id, "age_s": round(age_s)},
        )
    except Exception:
        _log.exception("[delivery] delivery_stalled emit failed for inbound %s", inbound_id)


def _write_pidfile(config: ConfigBoot, *, runtime: Path) -> None:
    if not acquire_pidfile(
        _pidfile(config, runtime=runtime), "services.wake.delivery_watchdog.daemon", pid=os.getpid()
    ):
        _log.info(
            "[delivery_watchdog] daemon already running (pidfile=%s), exiting",
            _pidfile(config, runtime=runtime),
        )
        sys.exit(1)


def _remove_pidfile(config: ConfigBoot, *, runtime: Path) -> None:
    remove_pidfile(_pidfile(config, runtime=runtime))


def _is_running(config: ConfigBoot, *, runtime: Path) -> bool:
    """Whether a daemon is already running (via its pidfile).

    Pid-reuse-safe: a live pid whose argv does not name this daemon's module
    is a recycled pid, not a running instance (audit round 2, P1)."""
    return pidfile_holds_daemon(
        _pidfile(config, runtime=runtime), "services.wake.delivery_watchdog.daemon"
    )


# Stale-claimed dead-letter cadence (Task #654): the sweep is time-gated (not
# tick-gated) so its real period is independent of the tick interval. 30s is
# plenty — the hazard is a resurrect re-delivering ancient rows, and a
# resurrect takes seconds to boot, so the sweep is virtually always ahead of
# it; the reconcile-side cutoff (agent/db/__init__.py) closes the residual race.
_CLAIMED_SWEEP_INTERVAL_S = 30.0


def _maybe_sweep_stale_inbounds(
    pool: ConnectionPool,
    threshold_s: float,
    idling_threshold_s: float,
    last_sweep_at: float,
) -> float:
    """Run stale-inbound dead-letter sweeps on the configured cadence.

    Return the new monotonic sweep timestamp. All sweeps are best-effort: a
    failure is logged, never raised, and the next gate window retries.
    """
    now_mono = time.monotonic()
    if now_mono - last_sweep_at < _CLAIMED_SWEEP_INTERVAL_S:
        return last_sweep_at
    try:
        dead_lettered = dead_letter_stale_claimed(pool, threshold_s, idling_threshold_s)
        if dead_lettered:
            _log.info(
                "[delivery] dead-lettered %s stale claimed row(s)",
                dead_lettered,
            )
        stale_resurrects = dead_letter_stale_pending_resurrects(pool, threshold_s)
        if stale_resurrects:
            _log.info(
                "[delivery] dead-lettered %s stale pending resurrect row(s)",
                stale_resurrects,
            )
        stale_terminated = dead_letter_stale_pending_terminated(pool, threshold_s)
        if stale_terminated:
            _log.info(
                "[delivery] dead-lettered %s stale pending terminated-owner row(s)",
                stale_terminated,
            )
        stale_pending_chats = dead_letter_stale_pending_chats(pool, threshold_s)
        if stale_pending_chats:
            _log.info(
                "[delivery] dead-lettered %s stale pending chat row(s) of terminated owner(s)",
                stale_pending_chats,
            )
    except Exception:
        _log.exception("[delivery] stale-inbound dead-letter sweep failed")
    return now_mono


async def scan_loop(pool: ConnectionPool, progress: LoopProgress) -> None:
    """Observe pending inputs and retire stale rows; never re-publish wakes."""
    interval = settings.daemon.delivery_watchdog_interval_seconds
    alerted: set[int] = set()
    last_sweep = 0.0
    while True:
        await round_loop.sleep_with_progress(progress, interval)
        observe_recovery_halts(pool)
        _, alerted = scan_once(pool, settings.daemon.delivery_watchdog_threshold_seconds, alerted)
        last_sweep = _maybe_sweep_stale_inbounds(
            pool,
            settings.daemon.delivery_watchdog_stale_claimed_threshold_seconds,
            settings.daemon.delivery_watchdog_stale_claimed_idling_threshold_seconds,
            last_sweep,
        )


# meiva:note
# Staleness ceiling of the stranded-wake loop, derived rather than guessed: one
# round runs up to `max_per_round` wakes back to back, and one wake makes at most
# two cluster dispatches, each bounded by the RPC client's own timeout and retry
# budget (`worst_case_dispatch_seconds`). A hardcoded ceiling would declare the
# loop stalled as soon as an operator raised either knob.
def stranded_wake_liveness_timeout_s(rpc: RpcClient) -> float:
    from ops.cluster.rpc_plans import worst_case_dispatch_seconds

    per_wake = 2 * worst_case_dispatch_seconds(rpc.config)
    per_round = max(settings.daemon.delivery_watchdog_stranded_wake_max_per_round, 1)
    return per_wake * per_round + _STRANDED_WAKE_ROUND_MARGIN_S


# meiva:note
# The delivery fallback as a resident loop of its own: a slow home-machine launch
# RPC delays this job only, never the stall scan. `run_rounds` skips a round while
# the database is unreachable and ends the process on any other unexpected
# exception, which the supervisor restarts.
async def stranded_wake_loop(
    pool: ConnectionPool,
    db: Database,
    bus: EventBus,
    machine: MachineIdentityReader,
    progress: LoopProgress,
    rpc: RpcClient,
) -> None:
    async def one_round() -> None:
        await stranded_wake_round(
            pool,
            db,
            bus,
            machine.name(),
            age_bound_s=settings.daemon.delivery_watchdog_stale_claimed_threshold_seconds,
            cooldown_s=settings.daemon.delivery_watchdog_stranded_wake_cooldown_seconds,
            max_per_round=settings.daemon.delivery_watchdog_stranded_wake_max_per_round,
            wake=partial(wake_stranded, rpc=rpc),
        )

    await round_loop.run_rounds(
        "stranded wake", progress, settings.daemon.delivery_watchdog_interval_seconds, one_round
    )


async def run(
    *,
    process_config: ConfigBoot,
    runtime: Path,
    database: Callable[[], Database],
    image: LoadedCommit,
    machine: MachineIdentityReader,
) -> None:
    """Start the daemon: pidfile -> healthz server -> connect DB -> loops."""
    if _is_running(process_config, runtime=runtime):
        _log.info(
            "[delivery] daemon already running (pidfile=%s), exiting",
            _pidfile(process_config, runtime=runtime),
        )
        sys.exit(1)

    _write_pidfile(process_config, runtime=runtime)
    _log.info("[delivery] pidfile written: %s", _pidfile(process_config, runtime=runtime))

    liveness = LivenessGroup(
        clock=Clock(clock_config_from_boot(process_config), timers=SYSTEM_TIMERS)
    )
    endpoint = _endpoint(process_config, runtime=runtime)
    health = await start_health_server(
        "delivery_watchdog", endpoint.health_port, home=meiva_home(), liveness=liveness, image=image
    )
    _log.info("[delivery] healthz listening on :%s", endpoint.health_port)

    db = database()
    pool = db.pool(max_size=_POOL_MAX_SIZE)
    bus = EventBus.from_settings(rng=_new_rng(), timers=SYSTEM_TIMERS)
    rpc = RpcClient.from_boot(process_config, timers=SYSTEM_TIMERS, rng=_new_rng())
    try:
        # meiva:note
        # One TaskGroup owns both resident loops, each with its own progress tracker so
        # a slow sibling cannot mask a stalled one; a loop that raises cancels its
        # sibling and ends the process, and the supervisor restarts it.
        async with asyncio.TaskGroup() as loops:
            loops.create_task(scan_loop(pool, liveness.register("scan", _SCAN_LIVENESS_TIMEOUT_S)))
            loops.create_task(
                stranded_wake_loop(
                    pool,
                    db,
                    bus,
                    machine,
                    liveness.register("stranded_wake", stranded_wake_liveness_timeout_s(rpc)),
                    rpc,
                )
            )
    finally:
        pool.close()
        await stop_health_server(health)
        _remove_pidfile(process_config, runtime=runtime)
        _log.info("[delivery] daemon stopped")


def main() -> None:
    """Entry point: init logger + run asyncio loop."""
    from base.deploy.schema.migrations import assert_schema_current

    image = LoadedCommit.capture()
    machine_config = ConfigBoot()
    machine_config.boot()
    machine = ConfiguredMachineIdentity(machine_config)
    process_home = meiva_home().resolve()
    # Pre-startup sanity: schema version must match code; raises SchemaVersionMismatch if not.
    assert_schema_current(machine_config.view.data_plane.db_url)
    version = CodeVersion(image)
    gate = ProcessDbGate(version=version.get, process="delivery_watchdog", end_process=hard_exit)

    def database() -> Database:
        return Database(
            db_config_from_boot(machine_config),
            gate=gate,
            direct_url=ClusterDirectUrl(machine.host, home=process_home),
        )

    pipeline = build_pipeline(
        machine=machine,
        home=process_home,
        now=Clock(clock_config_from_boot(machine_config), timers=SYSTEM_TIMERS).now,
        otlp_enabled=lambda: machine_config.view.observability.telemetry_otlp_enabled,
        otlp_endpoint=lambda: machine_config.view.observability.telemetry_otlp_endpoint,
        rng=_new_rng(),
    )
    init_gateway_process(
        name="delivery_watchdog",
        producer=lambda: pipeline,
        machine_reader=machine.name,
        image=image,
        home=process_home,
    )
    install_graceful_shutdown("delivery_watchdog")
    code = 0
    # `asyncio.Runner`, not `asyncio.run`: `run` closes in a `finally` that
    # awaits `shutdown_default_executor`, joining the default executor's
    # workers — and a stop signal must never wait on those (see `_hard_exit`).
    # The runner is therefore never closed: after the explicit drain below,
    # teardown is skipped by the hard exit.
    runner = asyncio.Runner()
    try:
        runner.run(
            run(
                process_config=machine_config,
                runtime=process_home / "run",
                database=database,
                image=image,
                machine=machine,
            )
        )
    except KeyboardInterrupt:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a retry must not abort the bounded exit
        _log.info("[delivery] interrupted, shutting down")
        # The signal path skips Runner's own cancellation, so drain the loop's
        # tasks explicitly: `run`'s finally still stops the health server,
        # closes the DB pool and removes the pidfile. The executor is
        # deliberately NOT drained.
        failures = cancel_and_drain(runner)
        if failures:
            _log.error("[delivery] async shutdown failed: %r", failures)
            code = 1
    except Exception:
        _log.exception("[delivery] fatal error, shutting down")
        code = 1
    _hard_exit(code)


if __name__ == "__main__":
    from base.log import prepare_process_logging

    prepare_process_logging()
    main()
