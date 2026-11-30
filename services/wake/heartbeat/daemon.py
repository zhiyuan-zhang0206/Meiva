import asyncio
import logging
import os
import random
import signal
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path

from psycopg_pool import ConnectionPool

from base.clock import SYSTEM_TIMERS, Clock, Timers
from base.clock.configuration import clock_config_from_boot
from base.cluster.dataplane.direct_url import ClusterDirectUrl
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot, settings
from base.daemon.endpoints import ServiceEndpoint, ServiceEndpoints
from base.daemon.health import start_health_server, stop_health_server
from base.daemon.loop_health import LivenessGroup
from base.daemon.shutdown import cancel_and_drain, install_graceful_shutdown
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import db_config_from_boot
from base.events.live.bus import EventBus
from base.host.exit_codes import hard_exit
from base.host.exit_codes import hard_exit as _hard_exit
from base.native_process.code_version import CodeVersion
from base.native_process.loaded_commit import LoadedCommit
from base.paths import meiva_home
from base.telemetry.pipeline_build import build_pipeline
from base.telemetry.process_logging import init_gateway_process
from ops.cluster import rpc as cluster_rpc
from services.pidfile import acquire_pidfile, pidfile_holds_daemon, remove_pidfile
from services.wake.heartbeat import completion_digest
from services.wake.heartbeat.liveness import LivenessConfig, run_liveness_pass
from services.wake.heartbeat.loops import LivenessRound, liveness_loop

_log = logging.getLogger("services.wake.heartbeat.daemon")


# meiva:note
# The process's random generator, built once at its entry for the event bus's retry jitter. Jitter
# is not a secret, so it is a plain `random.Random`.
def _new_rng() -> random.Random:
    return random.Random()  # noqa: S311


def _endpoint(config: ConfigBoot, *, runtime: Path) -> ServiceEndpoint:
    runtime.mkdir(parents=True, exist_ok=True)
    return ServiceEndpoints.from_boot(config, runtime=runtime).of("heartbeat")


def _pidfile(config: ConfigBoot, *, runtime: Path) -> Path:
    return _endpoint(config, runtime=runtime).pidfile


# Liveness staleness ceiling. The loop sleeps a long inter-poll interval (default
# 300s), so `sleep_with_liveness` beats every _LIVENESS_BEAT_STEP_S during that
# wait; the ceiling only has to exceed that step, not the whole interval. A
# genuinely wedged loop (a beat step that never returns) still trips /healthz 503
# -> watchdog respawn.
_LIVENESS_TIMEOUT_S = 60.0
# One digest round is a bounded read plus one delivery per completed agent-hour; the
# loop also beats during its 60 s waits.
_DIGEST_LIVENESS_TIMEOUT_S = 300.0


def write_pidfile(config: ConfigBoot, *, runtime: Path) -> None:
    if not acquire_pidfile(
        _pidfile(config, runtime=runtime), "services.wake.heartbeat.daemon", pid=os.getpid()
    ):
        _log.info(
            "[heartbeat] daemon already running (pidfile=%s), exiting",
            _pidfile(config, runtime=runtime),
        )
        sys.exit(1)


def _remove_pidfile(config: ConfigBoot, *, runtime: Path) -> None:
    remove_pidfile(_pidfile(config, runtime=runtime))


def _is_running(config: ConfigBoot, *, runtime: Path) -> bool:
    """Whether a daemon is already running (via its pidfile).

    Pid-reuse-safe: a live pid whose argv does not name this daemon's module
    is a recycled pid, not a running instance (audit round 2, P1)."""
    return pidfile_holds_daemon(_pidfile(config, runtime=runtime), "services.wake.heartbeat.daemon")


class AgentLivenessRound:
    def __init__(
        self, db: Database, pool: ConnectionPool, bus: EventBus, rpc: cluster_rpc.RpcClient
    ) -> None:
        self._db = db
        self._pool = pool
        self._bus = bus
        self._rpc = rpc

    async def run_round(self) -> None:
        await run_liveness_pass(
            self._db,
            self._pool,
            self._bus,
            probe=partial(self._rpc.dispatch_to_machine, self._db),
            config=LivenessConfig(settings.gateway.status_probe_timeout_seconds),
        )


async def run_loops(
    liveness_round: LivenessRound,
    digest_round: completion_digest.DigestRound,
    liveness: LivenessGroup,
    *,
    timers: Timers,
) -> None:
    liveness_progress = liveness.register("liveness", _LIVENESS_TIMEOUT_S)
    digest_progress = liveness.register("completion_digest", _DIGEST_LIVENESS_TIMEOUT_S)
    async with asyncio.TaskGroup() as loops:
        loops.create_task(liveness_loop(liveness_round, liveness_progress, timers=timers))
        loops.create_task(completion_digest.completion_digest_loop(digest_round, digest_progress))


async def run(
    *,
    process_config: ConfigBoot,
    runtime: Path,
    database: Callable[[], Database],
    image: LoadedCommit,
    machine: MachineIdentityReader,
    clock: Clock,
) -> None:
    """Start the daemon: healthz server -> write pidfile -> connect DB -> enter main loop."""
    if _is_running(process_config, runtime=runtime):
        _log.info(
            "[heartbeat] daemon already running (pidfile=%s), exiting",
            _pidfile(process_config, runtime=runtime),
        )
        sys.exit(1)

    # Publish the pidfile before binding healthz so identity-aware probes can verify it.
    write_pidfile(process_config, runtime=runtime)
    _log.info("[heartbeat] pidfile written: %s", _pidfile(process_config, runtime=runtime))

    liveness = LivenessGroup(clock=clock)
    endpoint = _endpoint(process_config, runtime=runtime)
    health = await start_health_server(
        "heartbeat", endpoint.health_port, home=meiva_home(), liveness=liveness, image=image
    )
    _log.info("[heartbeat] healthz listening on :%s", endpoint.health_port)

    db = database()
    pool = db.pool()
    bus = EventBus.from_settings(rng=_new_rng(), timers=clock)
    try:
        rpc = cluster_rpc.RpcClient.from_boot(process_config, timers=clock, rng=_new_rng())
        liveness_round = AgentLivenessRound(db, pool, bus, rpc)
        digest_round = completion_digest.CompletionDigestRound(
            pool, db, bus, machine, clock, completion_digest.DigestConfig(), rpc
        )
        await run_loops(
            liveness_round,
            digest_round,
            liveness,
            timers=clock,
        )
    finally:
        pool.close()
        await stop_health_server(health)
        _remove_pidfile(process_config, runtime=runtime)
        _log.info("[heartbeat] daemon stopped")


def main() -> None:
    """Entry point: init logger + run asyncio loop.

    SIGTERM (the graceful stop the fleet update sends) and Ctrl-C converge on
    the same `KeyboardInterrupt` unwind — see `base.daemon.shutdown`. `meiva stop`
    default force-kill does not reach this.
    """
    from base.deploy.schema.migrations import assert_schema_current

    image = LoadedCommit.capture()
    machine_config = ConfigBoot()
    machine_config.boot()
    machine = ConfiguredMachineIdentity(machine_config)
    process_home = meiva_home().resolve()
    # Pre-startup sanity: schema version must match code; raises SchemaVersionMismatch if not.
    version = CodeVersion(image)
    gate = ProcessDbGate(version=version.get, process="heartbeat", end_process=hard_exit)
    assert_schema_current(machine_config.view.data_plane.db_url, gate=gate)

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
        name="heartbeat",
        producer=lambda: pipeline,
        machine_reader=machine.name,
        image=image,
        home=process_home,
    )
    install_graceful_shutdown("heartbeat")
    code = 0
    # `asyncio.Runner`, not `asyncio.run`: `run` closes in a `finally` that
    # awaits `shutdown_default_executor`, joining the default executor's
    # workers — a stranded-hold grading pass among them — and a stop signal
    # must never wait on those (see `_hard_exit`). The runner is therefore
    # never closed: after the explicit drain below, teardown is skipped by the
    # hard exit.
    runner = asyncio.Runner()
    try:
        runner.run(
            run(
                process_config=machine_config,
                runtime=process_home / "run",
                database=database,
                image=image,
                machine=machine,
                clock=Clock.from_settings(),
            )
        )
    except KeyboardInterrupt:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a retry must not abort the bounded exit
        _log.info("[heartbeat] interrupted, shutting down")
        # The signal path skips Runner's own cancellation, so drain the loop's
        # tasks explicitly: run()'s finally still cancels the liveness loop,
        # closes the pool and stops the health server. The executor is
        # deliberately NOT drained.
        failures = cancel_and_drain(runner)
        if failures:
            _log.error("[heartbeat] async shutdown failed: %r", failures)
            code = 1
    except Exception:
        _log.exception("[heartbeat] daemon crashed — uncaught exception escaped run()")
        code = 1
    finally:
        _remove_pidfile(machine_config, runtime=process_home / "run")
    _hard_exit(code)


if __name__ == "__main__":
    from base.log import prepare_process_logging

    prepare_process_logging()
    main()
