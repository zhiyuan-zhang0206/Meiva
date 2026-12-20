"""Composition of the host delivery service with the external and Meiva Harness drivers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from uuid import UUID

from base.agents.context import HostedContext
from base.api_contracts.agent_contract import DEFAULT_HARNESS, Harness, is_built_in
from base.api_contracts.live_chat import RuntimeDraft, StepsUpdated, TimelineHead
from services.agent_runner.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    PreviousTurn,
    SenderLookup,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.activity import (
    HostUsageServices,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    compose_handoff,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_label import shown_labels
from services.agent_runner.agent_host.invocation.host_runtime.peer.live_chat import LiveChatWatch
from services.agent_runner.agent_host.invocation.host_runtime.quiesce import QuiesceGate
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from services.agent_runner.agent_host.invocation.provider.reply_stream import VisibleDraft
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile

from ...settlement.projection_store import latest_projected_turn
from ..birth import fresh_agent
from .delivery import DeliveryService
from .delivery_driver import HostDrivers
from .host_process import HostProcess


def _profile(
    config_for: Callable[[UUID], MeivaHarnessConfig | None],
    harness: RuntimeHarnesses,
    agent: UUID,
    harness_name: str,
) -> RecordProfile | None:
    if harness_name == "meiva":
        config = config_for(agent)
        if config is None:
            return None
        return RecordProfile(
            "meiva",
            meiva_database=config.database,
            meiva_thread_id=str(config.thread_id),
            fallback_model=config.model,
        )
    profile = harness.settings.get(agent)
    if profile is None:
        return None
    provider_home = profile.record_provider_home(harness_name)
    if provider_home is None:
        return None
    return RecordProfile(
        harness_name,  # pyright: ignore[reportArgumentType]
        provider_home=provider_home,
        workspace=profile.workspace,
        fallback_model=profile.model,
    )


def _draft_sink(watch: LiveChatWatch, agent: UUID, inbox_id: int) -> VisibleDraft:
    def publish(block: int, index: int, text: str) -> None:
        watch.publish(
            agent, RuntimeDraft(inbox_id=str(inbox_id), block=block, index=index, text=text)
        )

    return publish


def host_delivery(
    writes: HostLocalWrites,
    process: HostProcess,
    home: Path,
    active: set[UUID],
    harness: RuntimeHarnesses,
    sdk: HostSDKServer | None,
    watch: LiveChatWatch | None,
    usage: HostUsageServices,
) -> tuple[DeliveryService, dict[UUID, Harness], QuiesceGate, Callable[[UUID], Awaitable[None]]]:
    del home
    configured = {
        agent: config for agent, config in process.meiva_harness.items() if agent in active
    }
    configured_meiva = {agent for agent in active if is_built_in(harness.active_harness(agent))}
    if not active <= harness.settings.keys() | configured_meiva:
        raise RuntimeError("An active agent is missing its configured runtime")

    def meiva_config(agent: UUID) -> MeivaHarnessConfig | None:
        fallback = process.meiva_harness_fallbacks
        if fallback is not None and agent in fallback.configs:
            return fallback.configs[agent]
        return configured.get(agent)

    def meiva_label(agent: UUID, config: MeivaHarnessConfig) -> str | None:
        return shown_labels(writes, (agent,), lambda _agent: config.birth_label)[agent]

    driver = MeivaHarnessSessions(
        meiva_config,
        writes,
        clock=process.clock,
        questions=lambda agent: HostQuestions(writes, process.clock.now).read(agent),
        label_for=meiva_label,
        sdk=sdk if process.config.enable_sdk else None,
    )
    loop = asyncio.get_running_loop()
    quiesce = QuiesceGate(process.clock.now)

    def sender_lookup(agent: UUID) -> SenderLookup | None:
        del agent
        return harness.sender_lookup

    def hosted_context(agent: UUID) -> HostedContext | None:
        return None if harness.standing_context is None else harness.standing_context(agent)

    def timeline_changed(agent: UUID) -> None:
        if watch is not None:
            _ = loop.call_soon_threadsafe(watch.publish, agent, TimelineHead())

    async def admit(agent: UUID) -> bool:
        if not await drivers.ready(agent):
            return False
        quota = harness.quota
        active_harness = harness.active_harness(agent)
        if quota is None or active_harness is None:
            return True
        return await quota.admit(agent, active_harness)

    def steering_allowed(agent: UUID) -> bool:
        quota = harness.quota
        active_harness = harness.active_harness(agent)
        return quota is None or active_harness is None or quota.can_steer(agent, active_harness)

    def opening_notes(turn: HarnessTurn) -> tuple[object, ...]:
        return tuple(compose_handoff(turn))

    def frozen(agent: UUID) -> bool:
        with writes.local_turn_transaction(agent, write=False) as (_conn, state):
            return not state.writable

    async def previous(agent: UUID) -> PreviousTurn | None:
        with writes.local_turn_transaction(agent, write=False) as (conn, _):
            turn = latest_projected_turn(conn)
        if turn is None:
            return None
        text = (
            None
            if turn.publication_id is None
            else await harness.projection.read_latest_reply(agent, authorize=lambda _: None)
        )
        return PreviousTurn(turn.result, text)

    drivers = HostDrivers(
        writes,
        harness,
        driver,
        usage.usage_ledger.prices,
        partial(_profile, meiva_config, harness),
        usage.observe_delivery_turn,
    )
    service = DeliveryService(
        writes,
        process.clock,
        drivers,
        mint_selection=lambda: fresh_agent(process.clock).hex,
        sender_lookup=sender_lookup,
        hosted_context=hosted_context,
        active_handoff=harness.active_handoff,
        opening_notes=opening_notes,
        previous_turn=previous,
        draft_for=None if watch is None else partial(_draft_sink, watch),
        timeline_changed=timeline_changed,
        steps_changed=None if watch is None else lambda agent: watch.publish(agent, StepsUpdated()),
        admit=admit,
        steering_allowed=steering_allowed,
        frozen=frozen,
        block_new_claims=quiesce.is_quiescing,
        on_turn_finished=quiesce.notify_turn_finished,
        agent_lock=lambda agent: harness.locks.setdefault(agent, asyncio.Lock()),
    )
    harness.projection = replace(
        harness.projection,
        running_inboxes=service.running_inboxes,
        running_work=service.running_work,
        running_timing=service.running_timing,
    )
    harness.store.running = service.busy
    harness.retire_session = service.quiesce
    provider_roster = {
        agent: harness.active_harness(agent) or entry.harness
        for agent, entry in harness.settings.items()
    }
    for agent in active - provider_roster.keys():
        provider_roster[agent] = DEFAULT_HARNESS

    async def startup(agent: UUID) -> None:
        service.park(agent, await drivers.startup(agent))

    return service, provider_roster, quiesce, startup
