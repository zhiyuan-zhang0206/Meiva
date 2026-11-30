# meiva:note
# Agent-host daemon — the supervised process that runs every local agent's turns.
#
# The service roster owns wake dispatch, turns, health, boot and shutdown through this process.
#
# Usage:
#     .venv/bin/python -m services.agent_runner.agent_host.daemon
#
# ## Boot order, and why it is this one
#
# 1. **Instance lock and pidfile**, so a second instance cannot race the first for
#    turns. Independent exec clients can still own envelopes in `<home>/run/exec`;
#    the host does not delete their shared directory at startup.
# 2. **Process-scope boot** — trace export precedes models and skills materialize
#    once. Plugins load once (issue #170); new extensions require a host restart.
# 3. **The shared data plane** — workload and control pools. Native turns open the graph lazily.
#    Recover predecessor forces only with durable resource-free exec evidence.
# 4. **Healthz**, after boot, so a green probe means the host can take a turn.
# 5. **The dispatcher**, after serving is ready, so subscribed wakes are not lost.
#
# Shutdown joins dispatcher siblings and drains turns before collecting the
# installation's sampling refresh. Health and ownership callbacks still unwind;
# joined host pools close even if sampling reports an original failure.
# The host has no agent identity: process logs remain unattributed, agent events
# carry explicit identity, and the SDK entry rejects inherited child identity
# before boot work.

from __future__ import annotations

import asyncio
import logging
import os
import random
import secrets
import signal
import sys
from collections.abc import Awaitable, Callable, Collection, Coroutine, Iterable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from base.agents.context.browser_identity import BrowserAuthority, serve_browser_authority
from base.clock import SYSTEM_TIMERS, Timers
from base.cluster.dataplane.direct_url import ClusterDirectUrl
from base.log import logger, prepare_process_logging

# The executable owns inherited SDK posture; importing this module never boots it.
if __name__ == "__main__":
    prepare_process_logging()
    from base.native_process.child_env import inherited_process_env

    if "MEIVA_AGENT_ID" in inherited_process_env():
        raise RuntimeError("a shared agent host cannot inherit a launched-agent identity")
    from meiva.sdk_surface import process_context as _posture

    _posture.bind_host_process()

import psycopg
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from agent.execution.parent_facts import ParentFacts
from agent.llm import execute_code
from agent.ownership.hosted import settle_running_rows_at_start
from base.agents.context.clients import ClientSet
from base.api_contracts.agent_contract import Harness
from base.api_contracts.usage import ScheduledUsageReceipt
from base.clock import Clock
from base.clock.ids import new_uuid
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot
from base.daemon.endpoints import ServiceEndpoint, ServiceEndpoints
from base.daemon.health import PROBE_TIMEOUT_S, Liveness, start_health_server, stop_health_server
from base.daemon.shutdown import cancel_and_drain, install_graceful_shutdown
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import db_config_from_boot
from base.deploy.lifecycle.host_exit_message import (
    PLUGINS_RESTART_MESSAGE,
    clear_host_exit_message,
    consume_host_exit_message,
    write_host_exit_message,
)
from base.deploy.lifecycle.status_journal import operator_stop_in_progress
from base.deploy.release import editable_install
from base.deploy.timing import assert_clock_lattice, clock_values
from base.events.live.bus import EventBus, EventBusConfig
from base.host.exit_codes import hard_exit
from base.host.exit_codes import hard_exit as _hard_exit
from base.host.runtime_interpreter import external_plugin_read_root
from base.lm.catalog import ModelCatalog
from base.lm.harness.registration import SecureRandom
from base.lm.usage.receipt import UsageReceiptRuntime, UsageReceiptStore
from base.native_process.code_version import CodeVersion
from base.packages.composer_commands import CommandCatalog
from base.packages.plugins.extensions import ExtensionRegistry
from base.paths import logs_dir, run_dir
from base.paths.home import resolve_meiva_home
from meiva import skills as meiva_skills
from meiva.boot import clients_over, process_disable_entries
from meiva.sdk_surface import process_context
from meiva.sdk_surface.installation import Installation
from services.agent_runner.understanding.chunk_consumer import (
    DEFAULT_STARTUP_DELAY_SECONDS,
    understanding_loop_forever,
)

from ...pidfile import acquire_pidfile, pidfile_holds_daemon
from .dispatcher import InboundWakeDispatcher, TurnScheduler
from .exec_memory_guard import run_memory_guard_forever
from .health_routes import (
    cancel_turn_route,
    drain_transfer_source_route,
    prepare_harness_switch_route,
    release_agent_route,
    stats_route,
)
from .host import AgentHost
from .host_beat import ownership_beat_completion, report_event_loop_delay
from .lifecycle.configuration import (
    boot_process,
    handoff_source,
    host_policy,
    initialize_logging,
    load_host_installation,
    pool_bounds,
    relief_floor_bytes,
)
from .lifecycle.graceful_exit import (
    OwedRestart,
    serve_until_exit,
    write_exit_idle_notes,
    write_exit_restart,
)
from .lifecycle.instance import take_instance_lock
from .native_timeline import NativeTimelineWriter
from .pools import build_control_pool, build_shared_pool
from .pools import close_host_pools as close_host_pools
from .process_shutdown import close_host_runtime
from .process_shutdown import close_joined_host_pools as close_joined_host_pools
from .process_shutdown import close_process_owners as close_process_owners
from .runtime_timeline import publish_head
from .runtime_timeline_effects import run_publication_worker
from .stdout_log import rotate_stdout_log_forever, stdout_log_path

if TYPE_CHECKING:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    from agent.runtime.native.checkpoint import PublishTimeline, StageTimeline
    from agent.runtime.native.session import TurnCheckpoints


host_log = logging.getLogger("services.agent_runner.agent_host.daemon")

_MODULE = "services.agent_runner.agent_host.daemon"


def _endpoint(config: ConfigBoot, *, runtime: Path) -> ServiceEndpoint:
    return ServiceEndpoints.from_boot(config, runtime=runtime).of("agent_host")


def pidfile_path(config: ConfigBoot, *, runtime: Path) -> Path:
    return _endpoint(config, runtime=runtime).pidfile


def _claim_pidfile(endpoint: ServiceEndpoint) -> None:
    if is_running(endpoint):
        host_log.info("[agent-host] daemon already running (pidfile=%s), exiting", endpoint.pidfile)
        sys.exit(1)
    if not acquire_pidfile(endpoint.pidfile, _MODULE, pid=os.getpid()):
        host_log.info("[agent-host] could not acquire pidfile %s, exiting", endpoint.pidfile)
        sys.exit(1)


# meiva:note
# The liveness probe window the beat refreshes; the beat itself lives in host_beat.py.
_LIVENESS_TIMEOUT_S = 60.0


# Plugin-discovery watchdog (issue #170): the host loads external plugins
# exactly once per process (`meiva.sdk_surface.extensions.load_extensions`), so a plugin installed
# after boot is invisible to every agent on this runner until a restart. The
# runner's supervisor (watchdog -> healthcheck) restarts a dead host within a
# minute, so the fix is not a reload (plugin-spec-v2's S4 dispose contract is
# unimplemented — a second load would leak and fork class identity) but an
# intentional, ergonomic restart: watch $MEIVA_HOME/plugins, and on any change
# exit so the supervisor brings the host back with the new plugin loaded.
PLUGINS_POLL_INTERVAL_S = 30.0


def plugins_fingerprint(root: Path) -> str:
    """A cheap fingerprint of the external-plugin directory.

    One entry per plugin subdirectory: name + plugin.py (size, mtime_ns).
    Changing, adding, or removing a plugin changes the fingerprint; touching
    any other file under the dir does not. The directory itself missing is a
    valid state (no plugins) — the fingerprint is then empty, not an error.
    """
    if not root.exists():
        return ""
    parts: list[str] = []
    for sub in sorted(root.iterdir()):
        if not sub.is_dir():
            continue
        plugin_py = sub / "plugin.py"
        if not plugin_py.exists():
            continue
        st = plugin_py.stat()
        parts.append(f"{sub.name}:{st.st_size}:{st.st_mtime_ns}")
    return "|".join(parts)


# meiva:note
# Exit the host when the plugin directory changes under it. Runs for the daemon's whole
# life; on a fingerprint change it logs the names that changed and raises SIGTERM at
# itself, which starts the graceful exit: running turns settle at their restart, the
# drains run, then the supervisor restarts the host fresh.
# meiva:link services/agent_runner/agent_host/lifecycle/docs/graceful-exit.md
async def watch_plugins_for_restart(
    root: Path,
    *,
    interval_s: float,
    home: Path | None = None,
) -> None:
    baseline = plugins_fingerprint(root)
    while True:
        await asyncio.sleep(interval_s)
        now = plugins_fingerprint(root)
        if now == baseline:
            continue
        host_log.info(
            "[agent-host] external plugins changed under $MEIVA_HOME/plugins — "
            "restarting to load them (issue #170)"
        )
        if home is not None:
            write_host_exit_message(home, PLUGINS_RESTART_MESSAGE)
        signal.raise_signal(signal.SIGTERM)
        return


def background_loops(
    control_pool: AsyncConnectionPool[psycopg.AsyncConnection],
    db: Database,
    *,
    installation: Installation,
    config: ConfigBoot,
    clock: Clock,
    rng: random.Random,
    plugins_root: Path,
    stdout_log: Path,
    home: Path | None = None,
) -> dict[str, Coroutine[object, object, None]]:
    """The daemon's background maintenance and diagnostic loops.

    Split out of `run()` so the wiring is testable without booting the
    dispatcher: the rotator's existence is what keeps a traceback storm from
    filling the disk through the uncapped raw transcript (task #2356), and a
    regression that dropped it must turn a test red rather than silently reopen
    the gap. `run` starts them in one `TaskGroup`.
    """
    return {
        "plugins_watch": watch_plugins_for_restart(
            plugins_root, interval_s=PLUGINS_POLL_INTERVAL_S, home=home
        ),
        "stdout_log_rotate": rotate_stdout_log_forever(stdout_log),
        "exec_memory_guard": run_memory_guard_forever(host_log, os.getpid(), relief_floor_bytes()),
        "event_loop_delay": report_event_loop_delay(clock, probe_timeout_s=PROBE_TIMEOUT_S),
        "understanding_chunks": understanding_loop_forever(
            control_pool,
            db,
            [execute_code],
            catalog=installation.require_catalog(),
            keys=installation.require_provider_keys(),
            llm_override=config.view.lm.llm_override,
            config=config,
            clock=clock,
            rng=rng,
            startup_delay_seconds=DEFAULT_STARTUP_DELAY_SECONDS,
        ),
    }


async def build_checkpointer(
    pool: AsyncConnectionPool[psycopg.AsyncConnection],
    plugin_state_classes: Iterable[type[BaseModel]] = (),
    *,
    checkpoint_interval: int,
    expected_owner: UUID | None = None,
    machine: str | None = None,
    blob_cache_max_bytes: int | None = None,
    stage_timeline: StageTimeline | None = None,
    publish_timeline: PublishTimeline | None = None,
) -> AsyncPostgresSaver:
    """One saver for the whole host, over the workload pool.

    `plugin_state_classes` are the BaseModels the loaded plugins declare as state: the checkpoint
    serde must be allowed to decode them.

    No `setup()` call: the runner role holds no CREATE on the schema by design
    (task #1236), and the gateway owns langgraph's own migrations. A host booting
    against a schema that lacks the checkpoint tables fails on first use, loudly,
    which is the correct outcome for a runner that should never have been
    pointed at an unmigrated database.
    """
    from agent.runtime.native.checkpoint import PooledPostgresSaver
    from agent.startup import (
        wrap_saver_writes_with_loud_failure,
        wrap_saver_writes_with_nstep_interval,
    )
    from agent.state import build_checkpoint_serde
    from base.agents.history.delta_read_compat import wrap_saver_reads_with_delta_reconstruction

    checkpointer = PooledPostgresSaver.from_pool(
        pool,
        serde=build_checkpoint_serde(plugin_state_classes),
        expected_owner=expected_owner,
        machine=machine,
        blob_cache_max_bytes=blob_cache_max_bytes,
        stage_timeline=stage_timeline,
        publish_timeline=publish_timeline,
    )
    wrap_saver_writes_with_loud_failure(checkpointer)
    wrap_saver_writes_with_nstep_interval(
        checkpointer, checkpoint_interval, verify_coalesced_write=checkpointer.verify_incarnation
    )
    # Transition layer (tasks #3180/#3181): vanilla-era readers must see
    # delta-written threads' messages. Inert on vanilla-written data.
    wrap_saver_reads_with_delta_reconstruction(checkpointer)
    return checkpointer


async def open_host_pools(
    workload_pool: AsyncConnectionPool[psycopg.AsyncConnection],
    control_pool: AsyncConnectionPool[psycopg.AsyncConnection],
) -> None:
    """Open both client pools before the scheduler can run."""
    await workload_pool.open()
    await control_pool.open()


# meiva:note
# Whether a host is already running; a live pid whose argv does not name this module is recycled.
def is_running(endpoint: ServiceEndpoint) -> bool:
    return pidfile_holds_daemon(endpoint.pidfile, _MODULE)


def boot_handles(
    db: Database, config: ConfigBoot, rng: random.Random, *, timers: Timers
) -> tuple[
    AsyncConnectionPool[psycopg.AsyncConnection],
    AsyncConnectionPool[psycopg.AsyncConnection],
    EventBus,
    Database,
]:
    """The turn/checkpoint pool, the reserved control pool, the event bus and the database of one host."""
    bus = EventBus(
        EventBusConfig(
            redis_url=config.view.data_plane.redis_url,
            events_channel=config.view.data_plane.events_channel,
        ),
        rng=rng,
        timers=timers,
    )
    bounds = pool_bounds(config)
    return build_shared_pool(db, bounds), build_control_pool(db, bounds), bus, db


# meiva:note
# Run dispatcher siblings, joined before the owned heartbeat and turn drain.
async def run_dispatcher_group(
    loops: dict[str, Coroutine[object, object, None]],
    dispatch: Coroutine[object, object, None],
) -> None:
    try:
        async with asyncio.TaskGroup() as background:
            for name, loop in loops.items():
                background.create_task(loop, name=name)
            await dispatch
            # meiva:note
            # The dispatcher runs until cancelled; a return would leave the group waiting on loops that never end.
            raise RuntimeError("wake dispatcher exited without cancellation")
    finally:
        dispatch.close()


def _validate_native_state(extensions: ExtensionRegistry) -> object:
    from agent.state import plugin_state_schema

    return plugin_state_schema(extensions)


async def build_native_checkpoints(
    pool: AsyncConnectionPool[psycopg.AsyncConnection],
    extensions: Callable[[Harness], ExtensionRegistry],
    *,
    config: ConfigBoot,
    owner: UUID,
    machine: str,
    parent: ParentFacts,
    rng: random.Random,
    timeline_bus: EventBus | None = None,
) -> TurnCheckpoints:
    from agent.graph import build_graph  # pyright: ignore[reportUnknownVariableType]
    from agent.turn.hosted import native_runtime_factory

    registry = extensions(Harness.MEIVA)
    saver = await build_checkpointer(
        pool,
        [cls for _, cls in registry.state_classes()],
        checkpoint_interval=config.view.agent.checkpoint_interval,
        expected_owner=owner,
        machine=machine,
        blob_cache_max_bytes=config.view.daemon.host_checkpoint_blob_cache_mb * 1024 * 1024,
        stage_timeline=NativeTimelineWriter(config.view.agent.user_delivery_mode),
        publish_timeline=partial(publish_head, timeline_bus) if timeline_bus is not None else None,
    )
    return native_runtime_factory(saver, build_graph(saver, registry, parent=parent, rng=rng))


# meiva:note
# Enter the service-owned heartbeat group, settle boot, open health and serve until exit.
async def serve_host_lifecycle(
    host: AgentHost,
    scheduler: TurnScheduler,
    workload_pool: AsyncConnectionPool[psycopg.AsyncConnection],
    control_pool: AsyncConnectionPool[psycopg.AsyncConnection],
    installation: Installation,
    *,
    beat_coro: Coroutine[object, object, Exception | None],
    settle_coro: Coroutine[object, object, Collection[int]],
    open_health: Coroutine[object, object, asyncio.Server],
    serve_dispatch: Coroutine[object, object, None],
    write_restart: Callable[[int, str | None], Awaitable[OwedRestart]],
    read_exit_message: Callable[[], str | None],
    read_planned: Callable[[], bool],
    write_idle_notes: Callable[[str, frozenset[int]], Awaitable[int]] | None,
    clients: ClientSet | None = None,
    usage_receipts: UsageReceiptRuntime | None = None,
    instance_lock: int | None = None,
    pidfile: Path,
) -> None:
    beat: asyncio.Task[Exception | None] | None = None
    beat_tasks: asyncio.TaskGroup | None = None
    health: asyncio.Server | None = None
    try:
        beat_tasks = asyncio.TaskGroup()
        await beat_tasks.__aenter__()
        beat = beat_tasks.create_task(beat_coro, name="host-ownership-heartbeat")
        settled = await settle_coro
        logger.info("hosted boot settle: settled {n} stale running row(s)", n=len(settled))
        health = await open_health
        logger.info("hosted agent-runner started", event="host_started")
        try:
            await serve_until_exit(
                serve_dispatch,
                turns=scheduler,
                progress=host.turn_progress,
                write_restart=write_restart,
                read_exit_message=read_exit_message,
                read_planned=read_planned,
                write_idle_notes=write_idle_notes,
            )
        finally:
            try:
                await close_host_runtime(host, scheduler, beat, beat_tasks)
            finally:
                beat = beat_tasks = None
    finally:
        for coro in (beat_coro, settle_coro, open_health, serve_dispatch):
            coro.close()
        await close_process_owners(
            host,
            workload_pool,
            control_pool,
            installation,
            health,
            beat,
            beat_tasks,
            clients=clients,
            usage_receipts=usage_receipts,
            instance_lock=instance_lock,
            pidfile=pidfile,
            primary=sys.exception(),
        )
        host_log.info("[agent-host] daemon stopped")


# meiva:note
# The host process's random generator, built once per run for its sampling owner. Sampling is not a
# secret, so it is a plain `random.Random`.
def _new_rng() -> random.Random:
    return random.Random()  # noqa: S311


# meiva:note
# What this process looks like at the moment it spawns an exec child: the environment the child
# inherits, its working directory, the interpreter it re-executes, the checkout that interpreter
# belongs to and the one extra checkout its editable install may name. The host reads it once at
# boot and hands it to `build_graph`, which gives it to the exec process.
def read_parent_facts() -> ParentFacts:
    return ParentFacts(
        environ=dict(os.environ),
        cwd=Path.cwd().resolve(),
        executable=sys.executable,
        source_root=editable_install.current_interpreter_source_root(sys.executable),
        editable_roots=(Path.home() / "Meiva",),
    )


def _start_usage_receipts(home: Path, catalog: ModelCatalog) -> UsageReceiptRuntime | None:
    ledger = catalog.usage_ledger() if catalog.usage_ledger is not None else None
    if ledger is None:
        return None
    receipts = UsageReceiptRuntime(UsageReceiptStore(home, ledger.cluster), ledger)
    receipts.start()
    return receipts


async def run(
    *,
    config: ConfigBoot,
    database: Callable[[], Database],
    machine: MachineIdentityReader,
    home: Path,
    user_home: Path,
    disabled_entries: tuple[str, ...],
    clients: ClientSet | None = None,
    on_clients_owned: Callable[[], None] | None = None,
) -> None:
    """Boot the host and serve wakes in the order documented by this module."""
    assert_clock_lattice(
        clock_values(
            wedged_age_sec=config.view.daemon.wedged_agent_inbound_age_seconds,
            exec_node_timeout_s=config.view.sandbox.exec_node_timeout_seconds,
        )
    )
    instance_lock = take_instance_lock(home)
    endpoint = _endpoint(config, runtime=run_dir(home))
    _claim_pidfile(endpoint)
    clear_host_exit_message(home)
    from agent.process_boot import init_process_scope, land_cluster_extensions, process_trace_config
    from base.telemetry.otlp.trace_readiness import PROCESS_RECORDING

    rng = _new_rng()
    # meiva:note
    # The process's clock, built before the first thing that stamps with it: `init_process_scope`
    # takes it, and the same clock then stamps the messages this host hands off, so one
    # construction answers both.
    stamping = handoff_source(config)
    workload_pool, control_pool, bus, db = boot_handles(
        database(), config, rng, timers=SYSTEM_TIMERS
    )
    secure_rng = secrets.SystemRandom()
    browser_authority = BrowserAuthority(
        new_token=lambda: secure_rng.randbytes(32).hex(),
        now=stamping.clock.monotonic,
    )
    browser_server: asyncio.Server | None = None
    liveness = Liveness(_LIVENESS_TIMEOUT_S)
    installation: Installation | None = None
    host: AgentHost | None = None
    usage_receipts: UsageReceiptRuntime | None = None
    handed_off = False
    try:
        if on_clients_owned is not None:
            on_clients_owned()
        init_process_scope(
            machine=machine,
            home=home,
            trace=process_trace_config(config),
            environ=os.environ,
            readiness=PROCESS_RECORDING,
            now=stamping.clock.now,
        )
        land_cluster_extensions(db, home=home)
        local_machine = machine.name()
        await open_host_pools(workload_pool, control_pool)
        if clients is None:
            clients = clients_over(config, machine, lambda: db)
        installation, extensions = load_host_installation(
            config,
            clients=clients,
            rng=rng,
            home=home,
            disabled_entries=disabled_entries,
            validate_native_state=_validate_native_state,
        )
        runtime_owner = new_uuid(secure_rng)
        policy = host_policy(
            config,
            keys=installation.require_provider_keys(),
            rng=SecureRandom(secure_rng),
            pid=os.getpid(),
            user_home=user_home,
            python=Path(sys.executable),
        )
        usage_receipts = _start_usage_receipts(home, installation.require_catalog())
        host = AgentHost(
            pool=workload_pool,
            control_pool=control_pool,
            native_factory=partial(
                build_native_checkpoints,
                workload_pool,
                extensions,
                config=config,
                owner=runtime_owner,
                machine=local_machine,
                parent=replace(read_parent_facts(), browser_authority=browser_authority),
                rng=secure_rng,
                timeline_bus=bus,
            ),
            machine=machine,
            bus=bus,
            db=db,
            catalog=installation.require_catalog(),
            usage_receipts=(
                ScheduledUsageReceipt(usage_receipts.submit, usage_receipts.schedule_completed)
                if usage_receipts is not None
                else None
            ),
            policy=replace(policy, browser_authority=browser_authority),
            handoff_stamping=stamping,
            clients=clients,
            extensions_for=extensions,
            commands=CommandCatalog.system(
                skills=partial(meiva_skills.names_under, home=home, environ=policy.environ),
                home=home,
            ),
            plugin_configs=installation.configs,
            home=home,
            runtime_owner=runtime_owner,
        )
        scheduler = TurnScheduler(
            host.run_turn,
            activity_clock=host.last_active_at,
            config_fingerprint=host.turn_fingerprints.get,
            clock=stamping.clock,
            timers=stamping.clock,
            on_active_wake=host.notify_inbound,
        )
        host.bind_wake(scheduler.wake)
        host.bind_stop(scheduler)
        wait_s = float(config.view.agent.db_notify_wait_timeout_seconds)
        browser_server = await serve_browser_authority(home, browser_authority)
        handed_off = True
        await serve_host_lifecycle(
            host,
            scheduler,
            workload_pool,
            control_pool,
            installation,
            beat_coro=ownership_beat_completion(
                liveness,
                host,
                scheduler,
                local_machine,
                bus,
                read_alert_seconds=lambda: config.view.daemon.host_admission_wait_alert_seconds,
            ),
            settle_coro=settle_running_rows_at_start(control_pool, local_machine),
            open_health=start_health_server(
                "agent_host",
                endpoint.health_port,
                home=home,
                image=process_context.loaded_code_image(),
                liveness=liveness,
                extra_routes={
                    ("GET", "/stats"): stats_route(host, scheduler, pid=os.getpid(), home=home),
                    ("POST", "/cancel-turn"): cancel_turn_route(scheduler),
                    ("POST", "/drain-transfer-source"): drain_transfer_source_route(
                        scheduler,
                        retire_runtime=host.retire_agent_runtime,
                        pid=os.getpid(),
                        home=home,
                    ),
                    ("POST", "/release-agent"): release_agent_route(scheduler, host.release),
                    ("POST", "/prepare-harness-switch"): prepare_harness_switch_route(host),
                },
            ),
            serve_dispatch=run_dispatcher_group(
                {
                    **background_loops(
                        control_pool,
                        db,
                        installation=installation,
                        config=config,
                        clock=stamping.clock,
                        rng=rng,
                        plugins_root=external_plugin_read_root(home=home),
                        stdout_log=stdout_log_path(logs_dir=logs_dir(home=home)),
                        home=home,
                    ),
                    "timeline_publications": run_publication_worker(
                        db,
                        stamping.clock,
                        bus,
                        local_machine,
                        interval=wait_s,
                        budget=max(1, config.view.daemon.host_max_concurrent_turns),
                    ),
                },
                InboundWakeDispatcher(
                    bus,
                    scheduler,
                    timers=stamping.clock,
                    pending_scan=host.pending_inbound_wakes,
                    scan_interval_s=wait_s,
                    subscription_read_timeout_s=wait_s,
                ).run(),
            ),
            write_restart=partial(write_exit_restart, db, bus),
            read_exit_message=partial(consume_host_exit_message, home),
            read_planned=lambda: operator_stop_in_progress(home, now=stamping.clock.monotonic()),
            write_idle_notes=partial(write_exit_idle_notes, db, local_machine),
            clients=clients,
            usage_receipts=usage_receipts,
            instance_lock=instance_lock,
            pidfile=endpoint.pidfile,
        )
    finally:
        if browser_server is not None:
            await stop_health_server(browser_server)
        if not handed_off:
            await close_process_owners(
                host,
                workload_pool,
                control_pool,
                installation,
                None,
                None,
                None,
                clients=clients,
                usage_receipts=usage_receipts,
                instance_lock=instance_lock,
                pidfile=endpoint.pidfile,
                primary=sys.exception(),
            )
            host_log.info("[agent-host] daemon stopped")


def main() -> None:
    """Entry point: SDK posture, schema gate, logging, graceful shutdown, then the loop."""
    process_context.bind_host_process()
    from base.deploy.schema.migrations import assert_schema_current

    # meiva:note
    # This process entry resolves its home and reads the operator's process-disable list once,
    # before it composes the configuration owner or loads a single plugin.
    home = resolve_meiva_home()
    config = boot_process()
    disabled_entries = process_disable_entries()
    machine = ConfiguredMachineIdentity(config)
    version = CodeVersion(process_context.loaded_code_image())
    gate = ProcessDbGate(version=version.get, process="agent_host", end_process=hard_exit)
    assert_schema_current(config.view.data_plane.db_url, gate=gate)

    def database() -> Database:
        return Database(
            db_config_from_boot(config),
            gate=gate,
            direct_url=ClusterDirectUrl(machine.host, home=home),
        )

    clients = clients_over(config, machine, database)
    clients_handed_off = False

    def hand_off_clients() -> None:
        nonlocal clients_handed_off
        clients_handed_off = True

    initialize_logging(clients, machine, process_context.loaded_code_image(), home)
    code = 0
    # Runner avoids automatic shutdown_default_executor joins of to_thread
    # recorders. Explicit drain reaches run's cleanup; hard exit skips executor teardown.
    runner = asyncio.Runner()
    try:
        install_graceful_shutdown("agent_host")
        runner.run(
            run(
                config=config,
                database=database,
                machine=machine,
                home=home,
                user_home=Path.home(),
                disabled_entries=disabled_entries,
                clients=clients,
                on_clients_owned=hand_off_clients,
            )
        )
    except KeyboardInterrupt as interrupted:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a retry must not abort the bounded exit
        host_log.info("[agent-host] interrupted, shutting down")
        # Explicit task drain reaches run's health/turn/pool/pidfile cleanup
        # without joining default-executor workers.
        failures = cancel_and_drain(runner, interrupted_by=interrupted)
        if failures:
            host_log.error("[agent-host] async shutdown failed: %r", failures)
            code = 1
    except Exception:
        host_log.exception("[agent-host] fatal error, shutting down")
        code = 1
    finally:
        # A running host retains its clients when a turn cannot join. Only a
        # failure before that handoff belongs to this boot scope.
        if not clients_handed_off:
            try:
                clients.close()
            except BaseException as secondary:
                primary = sys.exception()
                if primary is not None:
                    primary.add_note(f"Host boot cleanup also failed: {secondary!r}")
                host_log.exception("[agent-host] process client cleanup failed")
                code = 1
    _hard_exit(code)


if __name__ == "__main__":
    main()
