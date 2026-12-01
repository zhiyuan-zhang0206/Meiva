# meiva:note
# Agent-host beat — the host's liveness and ownership heartbeat, and the checks that ride it.
#
# Every tick beats the liveness probe, reaps
# crash corpses, republishes the gateway's out-of-process breaker snapshot and reports
# admission queues that outlast their live alert bound. `serve_host_lifecycle` arms the
# group that runs this loop once, before boot settlement; the turn drain joins it before
# the pools close.
#
# It lives beside `daemon.py` rather than inside it because the loop is what the host arms
# and joins, and its wiring is testable without booting the dispatcher.

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Collection
from functools import partial
from pathlib import Path

import psycopg
from psycopg_pool import PoolTimeout
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoPermissionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from base.agents.observation.harness_background import (
    HARNESS_BACKGROUND_TTL_S,
    HARNESS_BACKGROUND_WRITE_TIMEOUT_S,
    AgentHarnessBackground,
    changed_background_agent_ids,
    write_harness_background,
)
from base.agents.observation.shell_counts import (
    SHELL_COUNTS_TTL_S,
    SHELL_COUNTS_WRITE_TIMEOUT_S,
    changed_agent_ids,
    write_shell_counts,
)
from base.agents.observation.turn_progress import TurnProgress
from base.clock import Clock
from base.daemon.health import Liveness
from base.deploy.progress_timeout import AGENT_HOST_BEAT_INTERVAL_S
from base.events.live.announce import publish_agent_updated
from base.events.live.bus import EventBus
from base.log import logger
from base.paths import run_dir
from base.sessions.pty.paths import ledger_path
from ops.cluster_status import agent_shell_counts

from .dispatcher import TurnScheduler
from .host import AgentHost

# meiva:note
# These lines belong to the agent host's one process log, wherever they are emitted.
host_log = logging.getLogger("services.agent_runner.agent_host.daemon")


# meiva:note
# Idle hosts still publish liveness; the same beat checks the control database, so its step is the lattice beat.
LIVENESS_BEAT_STEP_S = AGENT_HOST_BEAT_INTERVAL_S
BEAT_DB_TIMEOUT_S = 10.0
# meiva:note
# Gateway key presence proves the 15s host loop runs; four missed beats expire it.
_TURN_PROGRESS_HEARTBEAT_TTL_S = 60
TURN_PROGRESS_PUBLISH_TIMEOUT_S = 3.0


async def report_event_loop_delay(clock: Clock, *, probe_timeout_s: float) -> None:
    sample_s = probe_timeout_s / 2
    while True:
        deadline = clock.monotonic() + sample_s
        await clock.asleep(sample_s)
        delay_s = clock.monotonic() - deadline
        if delay_s >= sample_s:
            host_log.warning("[agent-host] event loop resumed %.3fs behind schedule", delay_s)


# meiva:note
# Best-effort Redis snapshot for the gateway's out-of-process breaker; known Redis
# outages log and return False so renewal continues while defects reach the owner.
async def publish_turn_progress_heartbeat(
    bus: EventBus,
    machine: str,
    active_agents: Collection[int],
    turn_progress: TurnProgress,
    *,
    timeout_s: float = TURN_PROGRESS_PUBLISH_TIMEOUT_S,
) -> bool:
    snapshots = {
        str(agent_id): snapshot
        for agent_id in sorted(active_agents)
        if (snapshot := turn_progress.snapshot(agent_id)) is not None
    }
    try:
        async with asyncio.timeout(timeout_s):
            await bus.async_redis().set(
                f"host_turn_progress:{machine}",
                json.dumps(snapshots, separators=(",", ":")),
                ex=_TURN_PROGRESS_HEARTBEAT_TTL_S,
            )
    except TimeoutError:
        host_log.warning("[agent-host] turn-progress heartbeat publish exceeded %.1fs", timeout_s)
        return False
    except (RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        host_log.warning(
            "[agent-host] turn-progress heartbeat publish failed — the gateway's "
            "breaker sees stale progress until it recovers",
            exc_info=True,
        )
        return False
    return True


# meiva:note
# The database beat's failure and its retry result are structured events, not only the log line
# the host already writes (task #5767): "at 01:36, what did the beat see" has to be answerable
# from the event stream, and a line that merely mentions the words must not count. `pool` names
# the leg that failed so a future second beat (another pool, another job) is distinguishable.
# meiva:link agent/docs/loop.md
def _report_database_beat_failure(
    machine: str, failures: int, error: str, *, will_exit: bool
) -> None:
    logger.warning(
        "the agent host's database beat failed {failures}/3 ({error}) — the beat checks the control database, so a failing beat is the first warning before the "
        "host exits",
        event="host_database_beat_failed",
        machine=machine,
        pool="host-reaper",
        failures=failures,
        limit=3,
        will_exit=will_exit,
        error=error,
    )


# meiva:note
# The other half of the same fact: a beat that failed and then succeeded says so, so an incident
# review pairs the failures with the recovery instead of reading the gap as silence.
# meiva:link agent/docs/loop.md
def _report_database_beat_recovery(machine: str, failures_cleared: int) -> None:
    logger.info(
        "the agent host's database beat recovered after {failures_cleared} consecutive failure(s)",
        event="host_database_beat_recovered",
        machine=machine,
        pool="host-reaper",
        failures_cleared=failures_cleared,
    )


# meiva:note
# Report a long queue episode without cancelling its intentionally silent turn.
def _report_long_admission_waits(
    host: AgentHost, *, read_alert_seconds: Callable[[], float]
) -> None:
    for agent_id, waited_s in host.admission.long_waiters(read_alert_seconds()):
        logger.warning(
            "hosted turn for agent {agent_id} has queued at the admission gate "
            "for {waited_s:.0f}s (limit {limit}, {queued} queued) — raise the "
            "limit or inspect the turns holding slots; the turn stays queued",
            event="host_admission_wait_exceeded",
            agent_id=agent_id,
            waited_s=round(waited_s, 1),
            limit=host.admission.limit,
            queued=host.admission.waiting,
        )


# meiva:note
# Liveness and database health, independent of the idle dispatcher.
# beat() precedes DB work — process health must not depend on the DB.
async def beat_forever(
    liveness: Liveness,
    host: AgentHost,
    scheduler: TurnScheduler,
    machine: str,
    bus: EventBus,
    *,
    read_alert_seconds: Callable[[], float],
    beat_db_timeout_s: float = BEAT_DB_TIMEOUT_S,
    beat_step_s: float = LIVENESS_BEAT_STEP_S,
    publish_timeout_s: float = TURN_PROGRESS_PUBLISH_TIMEOUT_S,
) -> None:
    heartbeat_ok = True
    beat_failures = 0
    while True:
        liveness.beat()
        try:
            await asyncio.wait_for(host.probe_database(), timeout=beat_db_timeout_s)
        except (TimeoutError, psycopg.OperationalError, PoolTimeout) as error:
            beat_failures += 1
            host_log.exception("[agent-host] database beat failed (%s/3)", beat_failures)
            _report_database_beat_failure(
                machine, beat_failures, type(error).__name__, will_exit=beat_failures >= 3
            )
            if beat_failures >= 3:
                raise
        else:
            if beat_failures:
                _report_database_beat_recovery(machine, beat_failures)
            beat_failures = 0
        published = await publish_turn_progress_heartbeat(
            bus, machine, scheduler.active_agents, host.turn_progress, timeout_s=publish_timeout_s
        )
        if published and not heartbeat_ok:
            host_log.info("[agent-host] turn-progress heartbeat publish recovered")
        heartbeat_ok = published
        _report_long_admission_waits(host, read_alert_seconds=read_alert_seconds)
        await asyncio.sleep(beat_step_s)


# meiva:note
# Propagate exhausted beat failures to the service task group.
async def ownership_beat_completion(
    liveness: Liveness,
    host: AgentHost,
    scheduler: TurnScheduler,
    machine: str,
    bus: EventBus,
    *,
    read_alert_seconds: Callable[[], float],
) -> Exception | None:
    await beat_forever(
        liveness,
        host,
        scheduler,
        machine,
        bus,
        read_alert_seconds=read_alert_seconds,
    )
    return None


async def stop_ownership_beat(beat: asyncio.Task[Exception | None] | None) -> None:
    if beat is not None:
        beat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            error = await beat
            if error is not None:
                raise error


# meiva:note
# Join the heartbeat and close its group without wrapping its retained error.
async def close_ownership_beat(
    beat: asyncio.Task[Exception | None] | None, tasks: asyncio.TaskGroup | None
) -> None:
    try:
        await stop_ownership_beat(beat)
    finally:
        if tasks is not None:
            await tasks.__aexit__(None, None, None)


SHELL_ACTIVITY_POLL_INTERVAL_S = 0.5
SHELL_ACTIVITY_REFRESH_INTERVAL_S = AGENT_HOST_BEAT_INTERVAL_S
SHELL_ACTIVITY_RETRY_BACKOFF_S = 5.0

type _LedgerMarker = tuple[int, int, int] | None


def _ledger_marker(path: Path) -> _LedgerMarker:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


# meiva:link gateway/inspect/docs/inspect.md
class ShellActivitySync:
    def __init__(
        self,
        *,
        bus: EventBus,
        machine: str,
        home: Path,
        clock: Clock,
        read_counts: Callable[[], dict[int, int]] | None = None,
        poll_interval_s: float = SHELL_ACTIVITY_POLL_INTERVAL_S,
        refresh_interval_s: float = SHELL_ACTIVITY_REFRESH_INTERVAL_S,
        retry_backoff_s: float = SHELL_ACTIVITY_RETRY_BACKOFF_S,
        ttl_s: int = SHELL_COUNTS_TTL_S,
        write_timeout_s: float = SHELL_COUNTS_WRITE_TIMEOUT_S,
    ) -> None:
        self._bus = bus
        self._machine = machine
        self._ledger_path = ledger_path(run_dir(home))
        self._clock = clock
        self._read_counts = (
            read_counts if read_counts is not None else partial(agent_shell_counts, home=home)
        )
        self._poll_interval_s = poll_interval_s
        self._refresh_interval_s = refresh_interval_s
        self._retry_backoff_s = retry_backoff_s
        self._ttl_s = ttl_s
        self._write_timeout_s = write_timeout_s
        self._last_marker: _LedgerMarker = None
        self._last_counts: dict[int, int] | None = None
        self._last_write_monotonic: float | None = None
        self._last_failure_monotonic: float | None = None

    async def sync_once(self) -> bool:
        marker = _ledger_marker(self._ledger_path)
        now = self._clock.monotonic()
        is_initial = self._last_counts is None
        marker_changed = marker != self._last_marker
        refresh_due = (
            self._last_write_monotonic is None
            or (now - self._last_write_monotonic) >= self._refresh_interval_s
        )
        if not (is_initial or marker_changed or refresh_due):
            return False
        if (
            self._last_failure_monotonic is not None
            and (now - self._last_failure_monotonic) < self._retry_backoff_s
        ):
            return False
        try:
            counts = await asyncio.to_thread(self._read_counts)
        except Exception:
            host_log.warning(
                "[agent-host] shell activity count read failed for %s",
                self._machine,
                exc_info=True,
            )
            self._last_failure_monotonic = now
            return False
        wrote = await write_shell_counts(
            self._bus,
            self._machine,
            counts,
            ttl_s=self._ttl_s,
            timeout_s=self._write_timeout_s,
        )
        if not wrote:
            self._last_failure_monotonic = now
            return False
        self._last_failure_monotonic = None
        previous = self._last_counts
        self._last_counts = dict(counts)
        self._last_marker = marker
        self._last_write_monotonic = now
        if previous is not None:
            for agent_id in changed_agent_ids(previous, counts):
                await publish_agent_updated(self._bus, agent_id)
        return True

    async def run_forever(self) -> None:
        while True:
            _ = await self.sync_once()
            await self._clock.asleep(self._poll_interval_s)


HARNESS_BACKGROUND_POLL_INTERVAL_S = 0.5
HARNESS_BACKGROUND_REFRESH_INTERVAL_S = AGENT_HOST_BEAT_INTERVAL_S
HARNESS_BACKGROUND_RETRY_BACKOFF_S = 5.0


# meiva:link gateway/inspect/docs/inspect.md
class HarnessBackgroundSync:
    def __init__(
        self,
        *,
        bus: EventBus,
        machine: str,
        clock: Clock,
        read_snapshot: Callable[[float], dict[int, AgentHarnessBackground]],
        poll_interval_s: float = HARNESS_BACKGROUND_POLL_INTERVAL_S,
        refresh_interval_s: float = HARNESS_BACKGROUND_REFRESH_INTERVAL_S,
        retry_backoff_s: float = HARNESS_BACKGROUND_RETRY_BACKOFF_S,
        ttl_s: int = HARNESS_BACKGROUND_TTL_S,
        write_timeout_s: float = HARNESS_BACKGROUND_WRITE_TIMEOUT_S,
    ) -> None:
        self._bus = bus
        self._machine = machine
        self._clock = clock
        self._read_snapshot = read_snapshot
        self._poll_interval_s = poll_interval_s
        self._refresh_interval_s = refresh_interval_s
        self._retry_backoff_s = retry_backoff_s
        self._ttl_s = ttl_s
        self._write_timeout_s = write_timeout_s
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._last_snapshot: dict[int, AgentHarnessBackground] | None = None
        self._last_write_monotonic: float | None = None
        self._last_failure_monotonic: float | None = None

    def notify(self) -> None:
        self._wake.set()

    async def sync_once(self) -> bool:
        async with self._lock:
            mono_now = self._clock.monotonic()
            wall_now = self._clock.now().timestamp()
            is_initial = self._last_snapshot is None
            try:
                snapshot = self._read_snapshot(wall_now)
            except Exception:
                host_log.warning(
                    "[agent-host] harness background snapshot read failed for %s",
                    self._machine,
                    exc_info=True,
                )
                self._last_failure_monotonic = mono_now
                return False
            changed = is_initial or snapshot != self._last_snapshot
            refresh_due = (
                self._last_write_monotonic is None
                or (mono_now - self._last_write_monotonic) >= self._refresh_interval_s
            )
            if not (changed or refresh_due):
                return False
            if (
                self._last_failure_monotonic is not None
                and (mono_now - self._last_failure_monotonic) < self._retry_backoff_s
            ):
                return False
            wrote = await write_harness_background(
                self._bus,
                self._machine,
                snapshot,
                ttl_s=self._ttl_s,
                timeout_s=self._write_timeout_s,
            )
            if not wrote:
                self._last_failure_monotonic = mono_now
                return False
            self._last_failure_monotonic = None
            previous = self._last_snapshot
            self._last_snapshot = dict(snapshot)
            self._last_write_monotonic = mono_now
            if previous is not None:
                for agent_id in changed_background_agent_ids(previous, snapshot):
                    await publish_agent_updated(self._bus, agent_id)
            return True

    async def _wait_interval(self) -> None:
        if self._wake.is_set():
            self._wake.clear()
            return
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._poll_interval_s):
                _ = await self._wake.wait()
        self._wake.clear()

    async def run_forever(self) -> None:
        while True:
            _ = await self.sync_once()
            await self._wait_interval()


def bind_harness_background_sync(
    host: AgentHost, *, bus: EventBus, machine: str, clock: Clock
) -> HarnessBackgroundSync:
    sync = HarnessBackgroundSync(
        bus=bus,
        machine=machine,
        clock=clock,
        read_snapshot=lambda now: host.harness_background_snapshot(now=now),
    )
    host.bind_background_sync(sync.notify, sync.sync_once)
    return sync
