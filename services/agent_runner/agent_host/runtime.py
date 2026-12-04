"""Per-agent cached runtime state for the hosted agent runner, plus the
wake-time admission of an agent's stored model configuration."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from langchain_core.language_models.chat_models import BaseChatModel
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from agent.process_boot import boot_agent_scope
from agent.runtime.external.session import record_harness_exit as record_harness_exit
from agent.runtime.native_contract import NativeResume
from agent.runtime.native_contract import StallTiming as StallTiming
from base.agents.birth.harness import verified_credential_revision
from base.agents.birth.harness_credentials import credential_revision
from base.agents.context.browser_identity import BrowserAuthority
from base.agents.inbox.harness_notice import insert_harness_notice
from base.agents.model.birth_config import uses_harness_model_selection
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Clock
from base.db import Database
from base.events.live.bus import EventBus
from base.host.env.agent_slices import AgentBrain, AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.factory import validate_model_launch
from base.lm.harness import (
    BackgroundWorkReporting,
    HarnessBridge,
    UnsolicitedOutput,
    UnsolicitedSink,
)
from base.lm.harness.engine import CloseEvidence, CredentialAuthority, TurnEngine
from base.lm.harness.handoff import HarnessContribution
from base.lm.harness.process import CloseResidueError, RetiringProcesses
from base.lm.harness.registration import RegistrationStore, SecureRandom
from base.lm.harness.registry import SessionRegistry
from base.lm.harness.session.evidence.fork import PinnedFork
from base.lm.harness.wiring import BridgeRootValues, HarnessOtlp, harness_bridge_for
from base.lm.registry import resolve_available_model
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host import TurnOutcome as TurnOutcome
from services.agent_runner.agent_host.scheduling import stored_config

__all__ = [
    "AgentRuntime",
    "HarnessOomPolicy",
    "HostCachePolicy",
    "HostPolicy",
    "HostStats",
    "PersonalDreamPolicy",
    "StallTiming",
    "TurnOutcome",
    "WorkspaceHygienePolicy",
    "admit_stored_model",
]


@dataclass(frozen=True)
class HarnessOomPolicy:
    visible_score_adj: int = 500
    hidden_score_adj: int = 800

    def score_for(self, *, display_to_user: bool) -> int:
        return self.visible_score_adj if display_to_user else self.hidden_score_adj


# meiva:note
# Per-turn local workspace directory hygiene thresholds read once at host boot (task #7521).
@dataclass(frozen=True)
class WorkspaceHygienePolicy:
    enabled: bool = True
    max_items_per_dir: int = 20
    remind_cooldown_seconds: int = 86400


# meiva:note
# Per-turn local personal memory Self-Dream thresholds read once at host boot (task #7522).
@dataclass(frozen=True)
class PersonalDreamPolicy:
    enabled: bool = True
    cooldown_seconds: int = 604800
    index_max_lines: int = 150
    max_files: int = 40


# meiva:note
# The runtime cache's bounds: how long an unused runtime stays warm and how many are kept.
@dataclass(frozen=True)
class HostCachePolicy:
    idle_ttl_seconds: float
    external_harness_idle_ttl_seconds: float
    size: int


# meiva:note
# What one host is configured with, read once by the composition root. Capacity, the cache
# limits, the model defaults, the registration lifetime and the stall bounds are values; a
# change to the cluster configuration reaches the host with its next start. `default_reader`
# and `clock_factory` are the two legacy readers the base context and slice APIs still take.
# Handoff stamping is a separate AgentHost resource and mints a pure policy for each use;
# this remaining reader-based host policy is not a pure configuration value.
#
# `provider_keys` is built by the daemon at boot, after the bootstrap delivered the keys to its
# environment.
@dataclass(frozen=True)
class HostPolicy:
    max_concurrent_turns: int
    provider_keys: ProviderKeys
    cache: HostCachePolicy
    default_model: str
    llm_override: str
    default_reader: Callable[[str, str], object]
    clock_factory: Callable[[], Clock]
    harness_registration_ttl_seconds: float
    stall: StallTiming
    # meiva:note
    # The environment an external harness session starts from (`child_env(...)`).
    harness_environ: Mapping[str, str]
    # meiva:note
    # The host process's own environment, which a spawned takeover relay's session environment is
    # projected from. The daemon root hands in its configuration's launch environment.
    environ: Mapping[str, str] = field(repr=False)
    # meiva:note
    # The generator the host draws identities and credentials from: a runtime's startup notice
    # key and each relay credential. The daemon root builds it once (a CSPRNG).
    rng: SecureRandom
    # meiva:note
    # The host process's pid, which a harness registration names as its controller.
    pid: int
    # meiva:note
    # The operating-system account's home (`~`), read once by the daemon root and handed to the
    # contexts the host builds.
    user_home: Path
    # meiva:note
    # The interpreter this host process runs on, read once by the daemon root beside the parent
    # facts it hands its exec children. The `meiva` console script a takeover relay starts is
    # installed beside it, so anything that needs that program derives it from this value.
    python: Path
    browser_authority: BrowserAuthority | None = None
    workspace_hygiene: WorkspaceHygienePolicy = field(default_factory=WorkspaceHygienePolicy)
    personal_dream: PersonalDreamPolicy = field(default_factory=PersonalDreamPolicy)
    harness_otlp: HarnessOtlp | None = None
    harness_oom: HarnessOomPolicy = field(default_factory=HarnessOomPolicy)
    user_delivery_mode: UserDeliveryMode = UserDeliveryMode.SDK
    harness_switch_stage_timeout_seconds: float = 10.0

    def resolve_slices(
        self,
        pins: Mapping[str, object],
        plugin_pins: Mapping[str, Mapping[str, object]],
        plugin_configs: Mapping[str, BaseModel] | None,
    ) -> AgentSlices:
        """Resolve the model at the existing slice boundary, with pins taking precedence."""
        pinned = pins.get("llm_model", self.default_model)
        if not isinstance(pinned, str):
            raise TypeError("the pinned llm_model must be a string")
        brain = AgentBrain(pinned)
        return AgentSlices.resolve(
            pins,
            plugin_pins,
            plugin_configs=plugin_configs,
            brain=brain,
            default_reader=self.default_reader,
        )


@dataclass
class AgentRuntime:
    fingerprint: str
    llm: BaseChatModel | None
    harness: Harness = Harness.MEIVA
    harness_bridge: TurnEngine | None = None
    incarnation: RuntimeIncarnation | None = None
    last_used: float = field(default_factory=time.monotonic)
    last_reconstruction: NativeResume | None = None


@dataclass
class HostStats:
    """Counters the /healthz payload exposes — the cheap half of the cold-build
    observability, whose expensive half is the `host_agent_prepared` event.

    `wakes_skipped` is the one to read on a multi-runner cluster: the dispatcher
    pattern is cluster-wide, so every runner sees every agent's wake and each
    skips the ones it does not own.

    `config_rejected` counts wakes whose bound model configuration cannot build.
    `config_normalized` counts wakes whose stored `llm_model` pin named a
    withdrawn model and was bound as its registered fallback instead.
    """

    cache_hits: int = 0
    cache_misses: int = 0
    turns_started: int = 0
    wakes_skipped: int = 0
    config_rejected: int = 0
    config_normalized: int = 0
    handoff_settle_retries: int = 0
    handoff_settle_failures: int = 0

    def as_payload(self) -> dict[str, int]:
        return {
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "turns_started": self.turns_started,
            "wakes_skipped": self.wakes_skipped,
            "config_rejected": self.config_rejected,
            "config_normalized": self.config_normalized,
            "handoff_settle_retries": self.handoff_settle_retries,
            "handoff_settle_failures": self.handoff_settle_failures,
        }


def admit_stored_model(
    pins: dict[str, object],
    *,
    agent_id: int,
    stored: stored_config.StoredConfig,
    stats: HostStats,
    rejected: dict[int, str],
    normalized: dict[int, str],
    catalog: ModelCatalog,
    keys: ProviderKeys,
    llm_override: str,
    default_model: str,
) -> bool:
    """Admit the stored model configuration a hosted wake is about to bind.

    Fail fast before ANY turn work — the status flip included: an overlay naming
    a model the registry does not know would otherwise explode inside
    `build_chat_model` on every wake (the dispatcher drops the task, the pending
    scan re-wakes the still-pending inbound, and the host loops on crash
    tracebacks — incident #2344). The effective model resolves exactly as the
    turn view does (overlay > birth > cluster default). A wake whose
    configuration cannot build is consumed without raising: the durable inbound
    stays pending, and a fixed overlay is served on the next scan.

    A pin naming a model the registry has since withdrawn is not refused: it is
    rewritten in place to its registered fallback, the same resolution
    `build_chat_model` would otherwise apply only at the final build. Binding
    the resolved id here means the turn view reads it, the usage attribution
    records it, and the exec children re-emitted from these pins inherit it —
    instead of a withdrawn pin leaking to every reader until the last build.

    Both outcomes are noted once per stored config state (fingerprint) in
    `rejected` / `normalized` and counted in `stats`; neither writes to the
    database. `pins` is mutated in place — the caller binds it after this
    returns True.

    Returns True when the wake may proceed, False when the configuration cannot
    build (the caller returns without a turn).
    """
    pinned_value = pins.get("llm_model")
    pinned = pinned_value if isinstance(pinned_value, str) else None
    model = pinned or default_model
    try:
        # meiva:note
        # A pinned model that is not a string cannot build; it is rejected here like an unknown model,
        # so the wake is consumed instead of raising into the dispatcher (#2344).
        if pinned_value and pinned is None:
            raise ValueError("llm_model must be a string")  # noqa: TRY301
        if Harness(stored.harness) is not Harness.MEIVA and not uses_harness_model_selection(
            stored.birth_config
        ):
            rejected.pop(agent_id, None)
            normalized.pop(agent_id, None)
            return True
        validate_model_launch(
            model=model,
            config=pins,
            catalog=catalog,
            keys=keys,
            llm_override=llm_override,
            harness=Harness(stored.harness),
        )
    except ValueError as exc:
        stats.config_rejected += 1
        if rejected.get(agent_id) != stored.fingerprint:
            rejected[agent_id] = stored.fingerprint
            logger.error(
                "hosted wake for agent {agent_id} rejected before turn — "
                "its model config cannot build: {reason}. Fix the agent's "
                "llm_model (restart(config_overlay=...) or the spawn "
                "overlay) and the next wake serves normally.",
                event="host_config_rejected",
                agent_id=agent_id,
                reason=str(exc),
            )
        return False
    rejected.pop(agent_id, None)
    if Harness(stored.harness) is Harness.MEIVA and pinned is not None:
        pinned_model = pinned
        resolved_model = resolve_available_model(pinned_model, models=catalog.models)
        if resolved_model != pinned_model:
            pins["llm_model"] = resolved_model
            stats.config_normalized += 1
            if normalized.get(agent_id) != stored.fingerprint:
                normalized[agent_id] = stored.fingerprint
                logger.warning(
                    "hosted wake for agent {agent_id} normalized its stored "
                    "llm_model {requested} -> {resolved} (withdrawn model); "
                    "the turn binds the registered fallback",
                    event="host_config_normalized",
                    agent_id=agent_id,
                    requested=pinned_model,
                    resolved=resolved_model,
                )
    return True


def resident_incarnation(
    runtime: AgentRuntime | None, fingerprint: str
) -> RuntimeIncarnation | None:
    if (
        runtime is not None
        and runtime.fingerprint == fingerprint
        and runtime.harness_bridge is not None
    ):
        return runtime.incarnation
    return None


async def cached_runtime(
    runtimes: OrderedDict[int, AgentRuntime],
    stats: HostStats,
    agent_id: int,
    fingerprint: str,
    slices: AgentSlices,
    build: Callable[[int, str, AgentSlices], Awaitable[AgentRuntime]],
    evict: Callable[[], None],
    *,
    retire: Callable[[int, AgentRuntime], None],
    policy: HostCachePolicy,
    monotonic: Callable[[], float],
    incarnation: RuntimeIncarnation | None = None,
) -> AgentRuntime:
    """Build and retain the existing cache entry; the host owns its lifetime."""
    cached = runtimes.get(agent_id)
    started = monotonic()
    reason = "cold"
    retains_writer = (
        cached is not None and incarnation is not None and cached.incarnation == incarnation
    )
    if (
        cached is not None
        and not retains_writer
        and idle_ttl_elapsed(cached, policy, now=started)
        and not holds_background_work(cached)
    ):
        retire(agent_id, runtimes.pop(agent_id))
        cached = None
        reason = "idle_expired"
    if (
        cached is not None
        and cached.fingerprint == fingerprint
        and (
            cached.harness_bridge is None
            or incarnation is None
            or incarnation.write_lease is None
            or retains_writer
        )
    ):
        cached.last_used = started
        runtimes.move_to_end(agent_id)
        stats.cache_hits += 1
        return cached

    if cached is not None:
        reason = "config_changed"
        retire(agent_id, runtimes.pop(agent_id))
    stats.cache_misses += 1
    runtime = await build(agent_id, fingerprint, slices)
    runtime.incarnation = incarnation
    runtime.last_used = monotonic()
    runtimes[agent_id] = runtime
    runtimes.move_to_end(agent_id)
    logger.info(
        "hosted runtime for agent {agent_id} built ({reason})",
        event="host_agent_prepared",
        agent_id=agent_id,
        reason=reason,
        duration_ms=round((runtime.last_used - started) * 1000),
    )
    evict()
    return runtime


# meiva:note
# Whether the runtime's external CLI is holding work a close would drop: a background command, a
# sub-agent, a timer the model set. Such a runtime is not idle however long it has been quiet. The
# answer comes from the session itself (`background_work()` on the bridge), so no harness is named
# here; a runtime with no bridge, or a bridge whose adapter cannot tell, holds nothing.
# meiva:link base/lm/harness/docs/background-work.md
def holds_background_work(runtime: AgentRuntime) -> bool:
    bridge = runtime.harness_bridge
    return isinstance(bridge, BackgroundWorkReporting) and bool(bridge.background_work())


def idle_ttl_elapsed(runtime: AgentRuntime, policy: HostCachePolicy, *, now: float) -> bool:
    ttl = (
        policy.external_harness_idle_ttl_seconds
        if runtime.harness_bridge is not None
        else policy.idle_ttl_seconds
    )
    return runtime.last_used < now - ttl


# meiva:note
# Evict idle runtimes by age and least-recent use; misses rebuild on wake. Active
# runtimes survive both bounds, including turns longer than the idle TTL; completion
# refreshes idle time and LRU position before eviction, and an over-budget warm cache
# returns to its configured size as active runtimes settle. A runtime whose external CLI holds
# background work counts as active for the idle TTL and is the last the size bound takes: it goes
# only when no idle runtime is left to evict, in least-recent order, and the caller reports it
# (the agent is told what was lost on its next input). What it evicted is returned so the caller
# can close the sessions those runtimes hold: dropping the entry is what retires an external
# harness runtime.
# meiva:link agent/graph/docs/harness-turn.md
def evict_runtimes(
    runtimes: OrderedDict[int, AgentRuntime],
    in_flight: set[int],
    *,
    policy: HostCachePolicy,
    now: float,
) -> list[tuple[int, AgentRuntime]]:
    expired: list[int] = []
    idle: list[int] = []
    busy: list[int] = []
    for agent_id, runtime in runtimes.items():
        if agent_id in in_flight:
            continue
        if holds_background_work(runtime):
            busy.append(agent_id)
        elif idle_ttl_elapsed(runtime, policy, now=now):
            expired.append(agent_id)
        else:
            idle.append(agent_id)
    over_capacity = max(0, len(runtimes) - len(expired) - policy.size)
    return [
        (agent_id, runtimes.pop(agent_id)) for agent_id in expired + (idle + busy)[:over_capacity]
    ]


async def read_last_active_at(pool: AsyncConnectionPool, agent_id: int) -> datetime | None:
    async with pool.connection() as conn:
        row = await (
            await conn.execute("SELECT last_active_at FROM agents_meta WHERE id = %s", (agent_id,))
        ).fetchone()
    return None if row is None else row[0]


ExitRecorder = Callable[[int, int | None, RuntimeIncarnation | None], Awaitable[None]]
CloseRecorder = Callable[[RuntimeIncarnation, CloseEvidence], Awaitable[None]]


async def build_runtime(
    agent_id: int,
    fingerprint: str,
    slices: AgentSlices,
    *,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    llm_override: str,
    home: Path,
    harness: Harness = Harness.MEIVA,
    birth_config: Mapping[str, object] | None = None,
    fork_source: int | PinnedFork | None = None,
    registry: SessionRegistry | None = None,
    registrations: RegistrationStore | None = None,
    registration_ttl_seconds: float,
    machine: str,
    harness_environ: Mapping[str, str],
    harness_root: BridgeRootValues,
    contributions: Iterable[HarnessContribution] = (),
    unsolicited: UnsolicitedSink | None = None,
    oom_score_adj: int | None = None,
) -> AgentRuntime:
    """Build the retained model after the host repaired its original admission."""
    llm, _binding = await boot_agent_scope(
        agent_id,
        slices.brain.llm_model,
        slices.overrides,
        catalog=catalog,
        keys=keys,
        llm_override=llm_override,
        home=home,
        harness=harness,
    )
    model = None
    effort = None
    if harness is not Harness.MEIVA and uses_harness_model_selection(birth_config):
        model = slices.brain.llm_model
        effort = slices.overrides.reasoning_effort or None
    bridge = harness_bridge_for(
        agent_id,
        harness,
        registry=registry,
        registrations=registrations,
        registration_ttl_seconds=registration_ttl_seconds,
        machine=machine,
        environ=harness_environ,
        root=harness_root,
        model=model,
        reasoning_effort=effort,
        skip_permissions=slices.harness_cli.harness_skip_permissions,
        contributions=contributions,
        unsolicited=unsolicited,
        home=home,
        fork_source=fork_source,
        oom_score_adj=oom_score_adj,
    )
    if bridge is not None:
        credential_home = Path(harness_environ["HOME"]) if harness_environ.get("HOME") else home

        async def read_revision() -> str | None:
            return await asyncio.to_thread(
                credential_revision, harness, home=credential_home, environ=harness_environ
            )

        async def verify_revision(previous: str) -> str | None:
            return await asyncio.to_thread(
                verified_credential_revision,
                harness,
                home=credential_home,
                environ=harness_environ,
                previous=previous,
            )

        bridge.credential_authority = CredentialAuthority(read_revision, verify_revision)
    return AgentRuntime(
        fingerprint=fingerprint,
        llm=llm,
        harness=harness,
        harness_bridge=bridge,
    )


def refresh_cached_runtime(
    runtimes: OrderedDict[int, AgentRuntime],
    in_flight: set[int],
    agent_id: int,
    evict: Callable[[], None],
    *,
    now: float,
) -> None:
    """Refresh the retained model's recency after the owned turn has finished."""
    cached = runtimes.get(agent_id)
    if cached is not None:
        cached.last_used = now
        runtimes.move_to_end(agent_id)
    in_flight.discard(agent_id)
    evict()


# meiva:note
# The refusal `HarnessSessions.join` raises while an agent's previous session may still hold
# its transcript; `running` names the residue pids still alive, or is None when the failed
# close could not say what it left.
# meiva:link agent/graph/docs/harness-turn.md
class HarnessCloseFenceError(RuntimeError):
    def __init__(
        self, agent_id: int, error: BaseException, running: tuple[int, ...] | None
    ) -> None:
        held = "its close failed" if running is None else f"pids {list(running)} still run"
        super().__init__(
            f"agent {agent_id}'s previous harness session may still hold its transcript "
            f"({held}): {error!r}"
        )
        self.running = running


# meiva:note
# Retain per-agent session closes until join fences the next build. Unsolicited
# reports share the task group so their writes stay off the session read loop.
# meiva:link agent/graph/docs/harness-turn.md
class HarnessSessions:
    def __init__(
        self,
        registrations: RegistrationStore,
        *,
        record_exit: ExitRecorder,
        clock: Clock,
        record_close: CloseRecorder | None = None,
    ) -> None:
        self._registrations = registrations
        self._clock = clock
        self._store_exit = record_exit
        self._store_close = record_close
        self._tasks = asyncio.TaskGroup()
        self._started = False
        self._pending: set[asyncio.Task[BaseException | None]] = set()
        self._retiring: dict[int, asyncio.Task[BaseException | None]] = {}
        self.retiring_processes = RetiringProcesses(clock)
        self.failures: list[BaseException] = []

    async def start(self) -> None:
        if self._started:
            return
        await self._tasks.__aenter__()
        self._started = True
        self._registrations.sweep(now=self._clock.now())

    def retire(
        self, agent_id: int, runtime: AgentRuntime, *, reason: str = "runtime retired"
    ) -> None:
        bridge = runtime.harness_bridge
        if bridge is None:
            return
        if not self._started:
            raise RuntimeError(
                "a harness session cannot be retired before the host's session owner started"
            )
        if agent_id in self._retiring:
            raise RuntimeError(f"agent {agent_id} already has a retiring harness session")
        if isinstance(bridge, HarnessBridge):
            self.retiring_processes.watch(agent_id, bridge.track_process_exit())
        task = self._tasks.create_task(
            self._close(agent_id, bridge, reason, runtime.incarnation),
            name=f"harness-close-{runtime.harness.value}-{agent_id}",
        )
        self._pending.add(task)
        self._retiring[agent_id] = task
        task.add_done_callback(self._collect)

    def abandon_retired(self, agent_id: int) -> None:
        self.retiring_processes.release(agent_id)
        if (task := self._retiring.pop(agent_id, None)) is not None:
            _ = task.cancel()
            logger.warning(
                "Released the previous harness close fence for agent {} after switching", agent_id
            )

    # meiva:note
    # A retired writer fences reuse of the same provider session until it exits.
    # meiva:link agent/graph/docs/harness-turn.md
    async def join(self, agent_id: int, *, timeout: float | None = None) -> None:
        task = self._retiring.get(agent_id)
        if task is None:
            return
        async with asyncio.timeout(timeout):
            error = await asyncio.shield(task)
        if error is not None:
            running = error.running() if isinstance(error, CloseResidueError) else None
            if running != ():
                raise HarnessCloseFenceError(agent_id, error, running) from error
            logger.info(
                "[{label}] {body}",
                label="harness",
                event="harness_close_residue_gone",
                agent_id=agent_id,
                body=(
                    f"agent {agent_id}: every process its last session left running has "
                    f"exited; admitting a new session"
                ),
            )
        await self.retiring_processes.verify(agent_id)
        if self._retiring.get(agent_id) is task:
            del self._retiring[agent_id]
            self.retiring_processes.release(agent_id)

    def notify(
        self,
        incarnation: RuntimeIncarnation,
        event: UnsolicitedOutput,
        *,
        db: Database,
        bus: EventBus,
    ) -> None:
        if not event.text.strip():
            return
        if not self._started:
            raise RuntimeError(
                "a harness notice cannot be written before the host's session owner started"
            )
        task = self._tasks.create_task(
            self._notify(incarnation, event, db=db, bus=bus),
            name=f"harness-notice-{incarnation.agent_id}",
        )
        self._pending.add(task)
        task.add_done_callback(self._collect)

    # meiva:link base/lm/harness/docs/attribution.md
    async def _notify(
        self,
        incarnation: RuntimeIncarnation,
        event: UnsolicitedOutput,
        *,
        db: Database,
        bus: EventBus,
    ) -> BaseException | None:
        try:
            inbound_id = await asyncio.to_thread(
                insert_harness_notice, db, bus, incarnation, event.text
            )
            if inbound_id is None:
                logger.debug("stale harness notice discarded", agent_id=incarnation.agent_id)
        except BaseException as error:
            logger.opt(exception=error).warning(
                "[{label}] {body}",
                label="harness",
                event="harness_notice_failed",
                body=f"agent {incarnation.agent_id}: lost unsolicited {event.source} output",
            )
        return None

    def _collect(self, task: asyncio.Task[BaseException | None]) -> None:
        self._pending.discard(task)
        try:
            error = task.result()
        except asyncio.CancelledError as cancelled:
            error = cancelled
        if error is not None:
            self.failures.append(error)
            logger.opt(exception=error).warning(
                "[{label}] {body}",
                label="harness",
                event="harness_close_failed",
                task_name=task.get_name(),
                body=f"retiring a harness session raised: {error!r}",
            )

    # meiva:note
    # One agent's failed teardown is a retained admission fence, not a TaskGroup
    # failure that cancels the other agents' teardown tasks.
    # meiva:link agent/graph/docs/harness-turn.md
    async def close_resident(self, agent_id: int, runtime: AgentRuntime) -> BaseException | None:
        if runtime.harness_bridge is None:
            return None
        return await self._close(
            agent_id, runtime.harness_bridge, "host shutdown", runtime.incarnation
        )

    async def _close(
        self,
        agent_id: int,
        bridge: TurnEngine,
        reason: str,
        incarnation: RuntimeIncarnation | None,
    ) -> BaseException | None:
        failure = None
        try:
            await bridge.close(reason=reason)
        except BaseException as error:
            failure = error
        if failure is None or bridge.exit_code is not None:
            await self._record_exit(agent_id, bridge.exit_code, incarnation)
        if (
            self._store_close is not None
            and incarnation is not None
            and isinstance(bridge, HarnessBridge)
            and (close := bridge.last_retirement) is not None
        ):
            try:
                await self._store_close(incarnation, close)
            except Exception as error:
                return failure or error
        return failure

    # meiva:note
    # The exit status is a diagnostic, not part of the teardown contract: a write that
    # raises must not turn a successful close into a retained admission fence (this
    # task's return value is what the next `join` raises on), so it is logged and
    # dropped instead of propagated.
    async def _record_exit(
        self, agent_id: int, exit_code: int | None, incarnation: RuntimeIncarnation | None
    ) -> None:
        try:
            await self._store_exit(agent_id, exit_code, incarnation)
        except BaseException as error:
            logger.opt(exception=error).warning(
                "[{label}] {body}",
                label="harness",
                event="harness_exit_record_failed",
                body=f"recording exit code {exit_code!r} for agent {agent_id} raised: {error!r}",
            )

    async def aclose(self) -> None:
        if not self._started:
            return
        self._started = False
        await self._tasks.__aexit__(None, None, None)
        if self.failures:
            logger.warning(
                "[{label}] {body}",
                label="harness",
                event="harness_close_failures",
                body=f"{len(self.failures)} session close(s) raised while running: "
                f"{self.failures!r}",
            )
