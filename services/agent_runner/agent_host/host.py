# meiva:note
# Local agents share admission and pools through an explicit turn context.
# Cold admission consumes interrupted inputs; restart and terminate settle transactionally at the turn boundary.

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from agent.db import claim_inbound_batch
from agent.ownership.hosted import explain_admission_refusal
from agent.runtime.external.session import record_retired_stops
from agent.runtime.native_contract import LoadNativeFactory, NativeResume, NativeSessionFactory
from agent.runtime.native_faults import (
    HostRestartRequiredError,
    TurnStallTimeoutError,
)
from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.context.identity import AgentIdentity
from base.agents.epochs.read import read_native_slice
from base.agents.messages.timestamp_policy import TimestampSource
from base.agents.observation.harness_background import AgentHarnessBackground
from base.agents.observation.turn_progress import TurnProgress
from base.agents.runtime_events.usage import usage_schema
from base.api_contracts.agent_contract import Harness
from base.api_contracts.usage import ScheduledUsageReceipt
from base.cluster.machine import MachineIdentityReader
from base.config.agent_pins import resolve_agent_config_pins
from base.db import Database
from base.events.live.announce import publish_agent_updated
from base.events.live.bus import EventBus
from base.events.live.publisher import AgentEventPublisher
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.harness import HarnessBridge, UnsolicitedOutput, format_fatal_reason
from base.lm.harness.registration import RegistrationStore
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.evidence.fork import PinnedFork
from base.lm.harness.wiring import BridgeRootValues
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.turn_identity import HostedServiceResources, HostedTurnResources
from base.packages.composer_commands import CommandCatalog
from base.packages.plugins.config_view import resolve_agent_plugin_pins
from base.packages.plugins.extensions import EMPTY, ExtensionRegistry
from base.paths import harness_registrations_dir, harness_sessions_dir, workspace_path
from ops.rpc_schemas import ReleaseAgentRequest, ReleaseAgentResponse
from services.agent_runner.agent_host.dispatcher import TurnScheduler
from services.agent_runner.agent_host.lifecycle.context_driver import drive_context
from services.agent_runner.agent_host.lifecycle.personal_dream import (
    check_and_remind_personal_dream,
)
from services.agent_runner.agent_host.lifecycle.release import (
    close_resident_runtimes,
    collect_harness_background,
    release_resources,
    retire_resident_runtime,
)
from services.agent_runner.agent_host.lifecycle.shutdown import close_host_resources
from services.agent_runner.agent_host.lifecycle.workspace_hygiene import (
    check_and_remind_workspace_hygiene,
)
from services.agent_runner.agent_host.lifecycle.workspace_hygiene_policy import (
    HygieneCheckOutcome,
)
from services.agent_runner.agent_host.runtime import (
    AgentRuntime,
    HarnessSessions,
    HostPolicy,
    HostStats,
    TurnOutcome,
    admit_stored_model,
    build_runtime,
    cached_runtime,
    evict_runtimes,
    holds_background_work,
    read_last_active_at,
    record_harness_exit,
    refresh_cached_runtime,
    resident_incarnation,
)
from services.agent_runner.agent_host.runtime_timeline import active_scope
from services.agent_runner.agent_host.scheduling.admission import AdmissionAttempts, TurnAdmission
from services.agent_runner.agent_host.scheduling.pending_wakes import scan_rows
from services.agent_runner.agent_host.scheduling.record_recovery.host_recovery import (
    HostRecordRecovery,
)
from services.agent_runner.agent_host.scheduling.wake_screening import (
    is_runnable,
    read_stored_config,
)
from services.agent_runner.agent_host.settlement import (
    close_hosted_turn,
    crash_halt_reason,
    wait_shielded_task,
)
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts, NativeDrafts
from services.agent_runner.agent_host.timeline.usage import stage_external_usage


class AgentHost:
    """Runs one agent's turns on demand, over shared machinery.
    `run_turn` is what `TurnScheduler` calls; the scheduler guarantees at most
    one concurrent call per agent. Admission also takes the process-shared
    workspace generation lock when competing with transfer actions.
    """

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool[psycopg.AsyncConnection],
        control_pool: AsyncConnectionPool[psycopg.AsyncConnection] | None = None,
        native_factory: LoadNativeFactory | NativeSessionFactory,
        extensions_for: Callable[[Harness], ExtensionRegistry] | None = None,
        machine: MachineIdentityReader,
        bus: EventBus,
        db: Database,
        catalog: ModelCatalog,
        policy: HostPolicy,
        handoff_stamping: TimestampSource,
        clients: ClientSet | None = None,
        usage_receipts: ScheduledUsageReceipt | None = None,
        publish_timeline_head: Callable[[int, int], Awaitable[None]] | None = None,
        extensions: ExtensionRegistry = EMPTY,
        commands: CommandCatalog | None = None,
        plugin_configs: Mapping[str, BaseModel] | None = None,
        home: Path,
        runtime_owner: UUID,
    ) -> None:
        self._home = home
        self._bus = bus
        self._db = db
        self._catalog = catalog
        self._usage_receipts = usage_receipts
        self._publish_timeline_head = publish_timeline_head
        self._policy = policy
        self._cache_monotonic = policy.clock_factory().timers.monotonic
        self._handoff_stamping = handoff_stamping
        self._clients = clients if clients is not None else ClientSet(database=lambda: db)
        self._extensions_for: Callable[[Harness], ExtensionRegistry] = (
            extensions_for if extensions_for is not None else lambda _harness: extensions
        )
        self._commands = commands
        self._plugin_configs = plugin_configs or {}
        self._pool = pool
        self._control_pool = control_pool if control_pool is not None else pool
        self._load_native = native_factory if callable(native_factory) else None
        self._native_factory = None if callable(native_factory) else native_factory
        self._native_lock = asyncio.Lock()
        self._machine_identity = machine
        self._machine = machine.name()
        self._wake: Callable[[int], object] | None = None
        self._stop: TurnScheduler | None = None
        self._bg_sync: tuple[Callable[[], None], Callable[[], Awaitable[bool]]] | None = None
        self._owner = runtime_owner
        self._runtimes: OrderedDict[int, AgentRuntime] = OrderedDict()
        self._harness_registry = FileSessionRegistry(harness_sessions_dir(home=home))
        self._record_recovery = HostRecordRecovery(
            self._control_pool,
            bus,
            self._harness_registry,
            home=home,
            environ=policy.harness_environ,
            machine=self._machine,
            rng=policy.rng,
            runtime_owner=runtime_owner,
            delivery_mode=policy.user_delivery_mode,
            publish_head=publish_timeline_head,
        )
        self._registrations = RegistrationStore(harness_registrations_dir(home=home))
        self._sessions = HarnessSessions(
            self._registrations,
            record_exit=partial(record_harness_exit, self._control_pool),
            record_close=partial(record_retired_stops, self._control_pool),
            clock=policy.clock_factory(),
        )
        self._rejected_configs: dict[int, str] = {}
        self._normalized_configs: dict[int, str] = {}
        self._in_flight: set[int] = set()
        self.turn_fingerprints: dict[int, str] = {}
        self.turn_progress = TurnProgress()
        self.admission = TurnAdmission(policy.max_concurrent_turns)
        self._admission_attempts = AdmissionAttempts(policy.rng, self._control_pool, home=home)
        self.stats = HostStats()
        self._resource_service = HostedServiceResources()

    @property
    def runtime_owner(self) -> UUID:
        """The immutable owner this actual hosted service advertises to health clients."""
        return self._owner

    # meiva:note
    # Hold single-flight through boot, execution and cleanup, including threads.
    # Outer cancellation retains unjoined turns; durable interrupts still cancel work.
    async def run_turn(self, agent_id: int) -> None:
        with self._resource_service.hold_turn(asyncio.current_task()):
            resources = await self._resource_service.turn()
            self.turn_fingerprints.pop(agent_id, None)
            work = asyncio.create_task(self._run_turn(agent_id, resources=resources))
            self._resource_service.retain_task(resources, work, settled=(TurnStallTimeoutError,))
            cancelled = False
            try:
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError:
                    cancelled = True
                    work.cancel()
                    await wait_shielded_task(work, timeout_s=self._policy.stall.unwind_timeout_s)
                work.result()
            finally:
                if not work.done():
                    raise HostRestartRequiredError("hosted work remains live after cancellation")
                if cancelled:
                    self.drop_agent(agent_id)
            if cancelled:
                raise asyncio.CancelledError

    async def _run_turn(self, agent_id: int, *, resources: HostedTurnResources | None) -> None:
        """Run to idle, re-reading ownership and configuration each turn boundary.
        Restart overlays reach the next turn even when its model remains cached.
        """
        await self._sessions.start()
        # Reset before any admission await: recovery may take time, and the
        # dispatcher's stall scan must not cancel this turn using its predecessor's clock.
        self.turn_progress.reset(agent_id)
        stored = await read_stored_config(self._control_pool, agent_id)
        if stored is None or not is_runnable(self._machine, agent_id, stored):
            self.stats.wakes_skipped += 1
            return
        self.turn_fingerprints[agent_id] = stored.fingerprint

        async with self.admission.admit(agent_id):
            pins = resolve_agent_config_pins(stored.config_overlay, stored.birth_config)
            plugin_pins = resolve_agent_plugin_pins(stored.config_overlay, self._plugin_configs)
            if not admit_stored_model(
                pins,
                agent_id=agent_id,
                stored=stored,
                stats=self.stats,
                rejected=self._rejected_configs,
                normalized=self._normalized_configs,
                catalog=self._catalog,
                keys=self._policy.provider_keys,
                llm_override=self._policy.llm_override,
                default_model=self._policy.default_model,
            ):
                return
            incarnation = await self._claim_runtime(agent_id, stored.fingerprint)
            if incarnation is None:
                refused = await explain_admission_refusal(
                    self._control_pool, agent_id, self._machine
                )
                logger.info(
                    "hosted turn for agent {agent_id} not started — {why}; skipping",
                    agent_id=agent_id,
                    why=refused.describe(),
                )
                return
            self.stats.turns_started += 1
            outcome = TurnOutcome(exited=False, crashed=False)
            halt_reason: str | None = None
            harness = Harness(stored.harness)
            try:
                await publish_agent_updated(self._bus, agent_id)
                slices = self._policy.resolve_slices(pins, plugin_pins, self._plugin_configs)
                runtime = await self._runtime_for(
                    agent_id,
                    stored.fingerprint,
                    slices,
                    incarnation=incarnation,
                    harness=harness,
                    birth_config=stored.birth_config,
                    fork_source=stored.pinned_fork or stored.fork_source_agent_id,
                    oom_score_adj=self._policy.harness_oom.score_for(
                        display_to_user=stored.display_to_user
                    ),
                )
                outcome = await self._drive_turns(
                    agent_id, runtime, slices, incarnation=incarnation, resources=resources
                )
                logger.debug("hosted turn finished for agent {agent_id}", agent_id=agent_id)
            except asyncio.CancelledError:
                # meiva:note
                # A cancelled turn (stale-turn scan, cancel route, force terminate, shutdown)
                # must not keep its runtime either: the next wake re-runs the
                # startup reconcile. External cancellation is not a corpse.
                self.drop_agent(agent_id)
                raise
            except Exception as exc:
                # The scheduler logs and drops the task; dropping the runtime
                # ensures the next admission re-runs startup reconciliation.
                # Record the first unresolved failure and settle the turn to idling.
                self.drop_agent(agent_id)
                outcome = TurnOutcome(
                    exited=False,
                    crashed=True,
                    fatal_reason=format_fatal_reason(exc),
                )
                halt_reason = crash_halt_reason(exc)
                raise
            finally:
                if outcome.crashed:
                    runtime_now = self._runtimes.get(agent_id)
                    if (
                        runtime_now is not None
                        and isinstance(runtime_now.harness_bridge, HarnessBridge)
                        and not runtime_now.harness_bridge.session_active
                    ):
                        self.drop_agent(agent_id)
                refresh_cached_runtime(
                    self._runtimes,
                    self._in_flight,
                    agent_id,
                    self._evict,
                    now=self._cache_monotonic(),
                )
                if self._bg_sync is not None:
                    self._bg_sync[0]()
                await close_hosted_turn(
                    self._pool,
                    self._control_pool,
                    self._bus,
                    incarnation,
                    outcome,
                    halt_reason=halt_reason,
                )
            await self._run_post_turn_checks(agent_id, outcome)

    async def _claim_runtime(self, agent_id: int, fingerprint: str) -> RuntimeIncarnation | None:
        self._evict()
        cached = self._runtimes.get(agent_id)
        resident = resident_incarnation(cached, fingerprint)
        self._in_flight.add(agent_id)
        try:
            if resident is None and cached is not None and cached.harness_bridge is not None:
                self.drop_agent(agent_id)
            await self._sessions.join(agent_id)
            incarnation = await self._admission_attempts.claim(
                agent_id,
                self._machine,
                self._owner,
                db=self._db,
                resident=resident,
            )
        except BaseException:
            self._in_flight.discard(agent_id)
            raise
        if incarnation is None:
            self._in_flight.discard(agent_id)
        return incarnation

    async def _run_post_turn_checks(self, agent_id: int, outcome: TurnOutcome) -> None:
        if not outcome.completed_idle or outcome.crashed or outcome.aborted or outcome.exited:
            return
        ws = workspace_path(self._home, agent_id)
        now_epoch = self._handoff_stamping.clock.now().timestamp()
        hygiene_outcome: HygieneCheckOutcome | None = None
        try:
            hygiene_outcome = await check_and_remind_workspace_hygiene(
                agent_id=agent_id,
                workspace_root=ws,
                policy=self._policy.workspace_hygiene,
                now_epoch=now_epoch,
                pool=self._pool,
                db=self._db,
                bus=self._bus,
            )
        except Exception:
            logger.opt(exception=True).warning(
                "workspace hygiene check failed for agent {agent_id} — ignoring",
                event="workspace_hygiene_check_failed",
                agent_id=agent_id,
            )
        if hygiene_outcome is HygieneCheckOutcome.REMINDED:
            return
        try:
            await check_and_remind_personal_dream(
                agent_id=agent_id,
                workspace_root=ws,
                shared_memory_path=self._home / "vault" / "memory",
                policy=self._policy.personal_dream,
                now_epoch=now_epoch,
                pool=self._pool,
                db=self._db,
                bus=self._bus,
            )
        except Exception:
            logger.opt(exception=True).warning(
                "personal dream check failed for agent {agent_id} — ignoring",
                event="personal_dream_check_failed",
                agent_id=agent_id,
            )

    async def _runtime_for(
        self,
        agent_id: int,
        fingerprint: str,
        slices: AgentSlices,
        *,
        incarnation: RuntimeIncarnation,
        harness: Harness = Harness.MEIVA,
        birth_config: Mapping[str, object] | None = None,
        fork_source: int | PinnedFork | None = None,
        oom_score_adj: int | None = None,
    ) -> AgentRuntime:
        """Build a cold/stale model from this turn's slices, or retain its cache."""
        return await cached_runtime(
            self._runtimes,
            self.stats,
            agent_id,
            fingerprint,
            slices,
            partial(
                self._build_runtime,
                incarnation=incarnation,
                harness=harness,
                birth_config=birth_config,
                fork_source=fork_source,
                oom_score_adj=oom_score_adj,
            ),
            self._evict,
            retire=self._retire_runtime,
            policy=self._policy.cache,
            monotonic=self._cache_monotonic,
            incarnation=incarnation,
        )

    # meiva:note
    # Every hosted turn builds its runtime here, so this is where the agent's retired
    # session is joined: without that wait the next turn starts a second CLI on the
    # session id the first one still holds.
    # meiva:link agent/graph/docs/harness-turn.md
    async def _build_runtime(
        self,
        agent_id: int,
        fingerprint: str,
        slices: AgentSlices,
        *,
        incarnation: RuntimeIncarnation | None,
        harness: Harness = Harness.MEIVA,
        birth_config: Mapping[str, object] | None = None,
        fork_source: int | PinnedFork | None = None,
        oom_score_adj: int | None = None,
    ) -> AgentRuntime:
        """Reconcile claimed inbounds, then prepare the model."""
        await self._sessions.join(agent_id)
        extensions = self._extensions_for(harness)
        if harness is Harness.MEIVA:
            from agent.startup import consume_claimed_inbounds

            await consume_claimed_inbounds(
                self._pool, agent_id, incarnation=incarnation, unknown_execution=True
            )
        return await build_runtime(
            agent_id,
            fingerprint,
            slices,
            catalog=self._catalog,
            keys=self._policy.provider_keys,
            llm_override=self._policy.llm_override,
            home=self._home,
            harness=harness,
            birth_config=birth_config,
            fork_source=fork_source,
            registry=self._harness_registry,
            registrations=self._registrations,
            registration_ttl_seconds=self._policy.harness_registration_ttl_seconds,
            machine=self._machine,
            harness_environ=self._policy.harness_environ,
            harness_root=BridgeRootValues(
                clock=self._policy.clock_factory(),
                controller_pid=self._policy.pid,
                caller_registry=self._policy.browser_authority,
                telemetry=self._policy.harness_otlp,
                handle_rng=self._policy.rng,
                own_turn=self._wake_resumed,
                timestamp_prefix=lambda: self._handoff_stamping.policy().prefix(),
            ),
            contributions=tuple(hc for _, hc in extensions.harness_contributions(harness)),
            unsolicited=partial(self._report_unsolicited, incarnation),
            oom_score_adj=oom_score_adj,
        )

    # meiva:link base/lm/harness/docs/attribution.md
    def _report_unsolicited(
        self, incarnation: RuntimeIncarnation | None, event: UnsolicitedOutput
    ) -> None:
        if incarnation is not None:
            self._sessions.notify(incarnation, event, db=self._db, bus=self._bus)

    def _retire_runtime(self, agent_id: int, runtime: AgentRuntime) -> None:
        had_bg = holds_background_work(runtime)
        self._sessions.retire(agent_id, runtime)
        if had_bg and self._bg_sync is not None:
            self._bg_sync[0]()

    def _evict(self) -> None:
        """Evict settled runtimes by idle age and least-recent use."""
        for agent_id, runtime in evict_runtimes(
            self._runtimes, self._in_flight, policy=self._policy.cache, now=self._cache_monotonic()
        ):
            if holds_background_work(runtime):
                logger.warning(
                    "agent {agent_id}: evicting a runtime whose CLI still holds background work "
                    "(cache over its bound of {size}); the agent is told what was lost",
                    event="harness_background_work_evicted",
                    agent_id=agent_id,
                    size=self._policy.cache.size,
                )
            self._retire_runtime(agent_id, runtime)

    # meiva:note
    # How many cached runtimes the host is keeping warm only because their external CLI holds
    # background work: the number a runner's operator reads to see what the keep-alive costs.
    # meiva:link base/lm/harness/docs/background-work.md
    def kept_alive_sessions(self) -> int:
        return sum(
            1
            for agent_id, runtime in self._runtimes.items()
            if agent_id not in self._in_flight and holds_background_work(runtime)
        )

    def harness_background_snapshot(self, *, now: float) -> dict[int, AgentHarnessBackground]:
        return collect_harness_background(self._runtimes, now=now)

    def bind_background_sync(
        self, notify: Callable[[], None], sync_now: Callable[[], Awaitable[bool]]
    ) -> None:
        self._bg_sync = (notify, sync_now)

    async def last_active_at(self, agent_id: int) -> datetime | None:
        """Read the scheduler's actual LLM activity clock."""
        return await read_last_active_at(self._control_pool, agent_id)

    async def pending_inbound_wakes(self) -> list[int]:
        self._evict()
        return await scan_rows(self._control_pool, self._machine)

    async def run_record_recovery(self, *, interval: float) -> None:
        await self._record_recovery.run(
            interval=interval, timers=self._policy.clock_factory().timers
        )

    # meiva:note
    # The scheduler that runs this host's turns takes `run_turn`, so the host cannot take the
    # scheduler at construction: the daemon binds its `wake` once, right after building it.
    # A host without one (a test, a tool) leaves a resumed turn to the pending scan.
    def bind_wake(self, wake: Callable[[int], object]) -> None:
        if self._wake is not None:
            raise RuntimeError("this host already has a wake bound")
        self._wake = wake

    def bind_stop(self, scheduler: TurnScheduler) -> None:
        if self._stop is not None:
            raise RuntimeError("this host already has a scheduler bound for its stop")
        self._stop = scheduler

    def exiting(self) -> bool:
        return self._stop is not None and self._stop.in_stop()

    # meiva:note
    # An inbound wake for an agent whose invocation is running reaches its external harness engine, so
    # the graph delivers the new input without polling the queue.
    # meiva:link agent/graph/docs/harness-turn.md
    def notify_inbound(self, agent_id: int) -> None:
        runtime = self._runtimes.get(agent_id)
        if runtime is not None and runtime.harness_bridge is not None:
            runtime.harness_bridge.notify_inbound()

    def _wake_resumed(self, agent_id: int) -> None:
        if self._wake is not None:
            self._wake(agent_id)

    def drop_agent(self, agent_id: int) -> None:
        """Retire the cached runtime while preserving the checkpoint."""
        runtime = self._runtimes.pop(agent_id, None)
        if runtime is not None:
            self._retire_runtime(agent_id, runtime)

    async def retire_agent_runtime(self, agent_id: int) -> None:
        await retire_resident_runtime(
            agent_id,
            runtimes=self._runtimes,
            sessions=self._sessions,
            bg_sync=self._bg_sync,
            bus=self._bus,
            machine=self._machine,
            now=self._policy.clock_factory().now().timestamp(),
        )

    async def release(self, agent_id: int, body: ReleaseAgentRequest) -> ReleaseAgentResponse:
        await self.retire_agent_runtime(agent_id)
        return await release_resources(
            agent_id,
            body,
            pool=self._control_pool,
            bus=self._bus,
            machine=self._machine,
            home=self._home,
        )

    async def _close_runtimes(self) -> None:
        force_clear = self._bg_sync is not None
        await close_resident_runtimes(
            self._sessions, self._bus, self._machine, self._runtimes, force_clear=force_clear
        )

    async def _timeline_drafts(
        self, incarnation: RuntimeIncarnation, resources: HostedTurnResources | None
    ) -> NativeDrafts | None:
        lease = incarnation.write_lease
        if resources is None or lease is None or lease.harness != "meiva":
            return None
        async with self._control_pool.connection() as conn:
            scope = await active_scope(conn, incarnation.agent_id, self._policy.user_delivery_mode)
        return NativeDrafts(scope, lease, resources) if scope is not None else None

    async def _drive_turns(
        self,
        agent_id: int,
        runtime: AgentRuntime,
        slices: AgentSlices,
        *,
        incarnation: RuntimeIncarnation,
        resources: HostedTurnResources | None,
    ) -> TurnOutcome:
        async with self._control_pool.connection() as conn:
            usage_enabled = (
                incarnation.write_lease is not None
                and await usage_schema(conn)
                and await active_scope(conn, agent_id, self._policy.user_delivery_mode) is not None
            )
        event_publisher = AgentEventPublisher(
            self._bus.async_redis(),
            self._bus.channel,
            agent_id=agent_id,
            auth_retry=self._bus.auth_retry,
            live_companion=await self._timeline_drafts(incarnation, resources),
        )
        external_drafts = (
            ExternalDrafts(
                self._control_pool,
                incarnation,
                self._policy.user_delivery_mode,
                event_publisher.emit,
                self._publish_timeline_head,
                bus=self._bus,
                clock=self._policy.clock_factory(),
            )
            if runtime.harness is not Harness.MEIVA
            else None
        )
        ctx = MeivaContext(
            machine=self._machine_identity,
            ops_pool=self._pool,
            llm=runtime.llm,
            catalog=self._catalog,
            usage_receipts=self._usage_receipts,
            seal_native_usage=usage_enabled and runtime.harness is Harness.MEIVA,
            stage_external_usage=partial(stage_external_usage, self._control_pool, incarnation)
            if runtime.harness is not Harness.MEIVA
            else None,
            provider_keys=self._policy.provider_keys,
            event_publisher=event_publisher,
            observe_external_timeline=external_drafts.observe if external_drafts else None,
            db=self._db,
            clock_factory=self._policy.clock_factory,
            meiva_home=self._home,
            user_home=self._policy.user_home,
            environ=self._policy.environ,
            rng=self._policy.rng,
            bus=self._bus,
            agent=slices,
            native_epoch_slice=(
                await read_native_slice(self._control_pool, agent_id, runtime.harness)
                if runtime.harness is Harness.MEIVA
                else None
            ),
            extensions=self._extensions_for(runtime.harness),
            commands=self._commands,
            turn_progress=self.turn_progress,
            host_exiting=self.exiting,
            identity=AgentIdentity(agent_id=agent_id, owns_loop=True),
            original_incarnation=incarnation,
            hosted_resources=resources,
            clients=self._clients,
            harness=runtime.harness,
            harness_bridge=runtime.harness_bridge,
        )
        if not await self._record_recovery.before_turn(incarnation, runtime.harness):
            return TurnOutcome(exited=False, crashed=False)
        if runtime.harness is Harness.MEIVA:

            async def invoke_native(aid: int, context: MeivaContext) -> TurnOutcome:
                res, retained = await self._run_native(aid, context, runtime.last_reconstruction)
                runtime.last_reconstruction = retained
                return res

            outcome = await drive_context(agent_id, ctx, invoke_native)
        else:
            from services.agent_runner.agent_host.lifecycle.external_driver import drive_external

            outcome = await drive_context(
                agent_id,
                ctx,
                partial(
                    drive_external,
                    control_pool=self._control_pool,
                    drop_agent=self.drop_agent,
                    wake_resumed=self._wake_resumed,
                    join_session=self._sessions.join,
                ),
            )
        await self._record_recovery.recover(incarnation)
        if external_drafts is not None:
            await external_drafts.finish(force=True)
        return outcome

    async def _get_native_factory(self) -> NativeSessionFactory:
        async with self._native_lock:
            if self._native_factory is None:
                if self._load_native is None:
                    raise RuntimeError("the host has no Native runtime factory")
                self._native_factory = await self._load_native()
            return self._native_factory

    async def _invoke_until_done(self, agent_id: int, ctx: MeivaContext) -> TurnOutcome:
        outcome, _ = await self._run_native(agent_id, ctx, None)
        return outcome

    async def _run_native(
        self, agent_id: int, ctx: MeivaContext, resume: NativeResume | None
    ) -> tuple[TurnOutcome, NativeResume | None]:
        from base.agents.epochs.extent import extent_reader_at
        from services.agent_runner.agent_host.invocation.driver import (
            InvocationHooks,
            drive_native_session,
            hosted_native_stops,
        )

        if ctx.hosted_resources is not None and ctx.ops_pool is not None:
            ctx = replace(
                ctx,
                claim_native_inbox=partial(
                    claim_inbound_batch,
                    ctx.ops_pool,
                    agent_id,
                    incarnation=ctx.original_incarnation,
                ),
            )
        factory = await self._get_native_factory()
        return await drive_native_session(
            agent_id,
            ctx,
            factory.session(
                agent_id, ctx, self._policy.stall, stops=hosted_native_stops(ctx, agent_id)
            ),
            resume=resume,
            pool=self._control_pool,
            planned_stop=lambda: self._stop is not None and self._stop.in_planned_stop(),
            hooks=InvocationHooks(
                drop_agent=self.drop_agent,
                wake_resumed=self._wake_resumed,
                home=self._home,
                read_extent=extent_reader_at(self._home, self._policy.environ),
                join_session=self._sessions.join,
            ),
        )

    @property
    def resources_joined(self) -> bool:
        return self._resource_service.joined

    async def aclose(self, *, resource_deadline: float | None = None) -> None:
        """Join retained resources before closing clients and releasing owners.

        Failed scopes remain unresolved; the daemon closes pools only after this join.
        """
        await close_host_resources(
            self._resource_service,
            self._clients,
            close_runtimes=self._close_runtimes,
            resource_deadline=resource_deadline,
        )

    async def probe_database(self) -> None:
        """Check the hosted control connection used for durable admission."""
        async with self._control_pool.connection() as conn:
            _ = await conn.execute("SELECT 1")
