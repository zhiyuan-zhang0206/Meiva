"""Composition of the host delivery service with the external and Meiva Harness drivers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from base.api_contracts.conversation.timeline.timeline_v4 import TimelineItemV4
from base.api_contracts.runtime.agent.agent_contract import DEFAULT_HARNESS, Harness, is_built_in
from mmhr.agent_host.invocation.external.harness_adapter import HarnessAdapterPort
from mmhr.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from mmhr.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from mmhr.agent_host.invocation.external.resident_policy import ResidentPolicy
from mmhr.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    PreviousTurn,
    SenderLookup,
)
from mmhr.agent_host.invocation.host_runtime.interactions.activity import (
    HostUsageServices,
)
from mmhr.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from mmhr.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    compose_handoff,
)
from mmhr.agent_host.invocation.host_runtime.quiesce import QuiesceGate
from mmhr.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from mmhr.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from mmhr.agent_host.invocation.hosted_memory import HostedMemory
from mmhr.agent_host.invocation.provider.records.record_analysis import RecordReadings
from mmhr.agent_host.invocation.roster_changes import WatchedDict
from mmhr.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from mmhr.domain.to_user.markdown_images import (
    MarkdownImageCache,
    enrich_item_markdown_images,
)

from ...projected_turn import ProjectedTurn
from ...settlement.projection_store import latest_projected_turn
from ..birth import fresh_agent
from .delivery import DeliveryService
from .delivery_loop.delivery_driver import HostDrivers
from .delivery_loop.external_adapter import ExternalHarnessAdapter
from .delivery_loop.meiva_adapter import MeivaHarnessAdapter
from .host_process import HostProcess


def build_host_drivers(
    writes: HostLocalWrites,
    harness: RuntimeHarnesses,
    meiva: MeivaHarnessSessions,
    recorded_calls: RecordedCallBooks,
) -> HostDrivers:
    readings = RecordReadings()
    external = ExternalHarnessAdapter(harness, writes, recorded_calls, readings)
    native = MeivaHarnessAdapter(
        meiva, writes, harness.initial.context_usage_store, harness.initial.input_context
    )
    adapters: dict[Harness, HarnessAdapterPort] = {
        Harness.MEIVA: native,
        Harness.CLAUDE_CODE: external,
        Harness.CODEX: external,
        Harness.ANTIGRAVITY: external,
    }
    return HostDrivers(
        writes,
        harness.clock,
        harness.active_harness,
        harness.active_handoff,
        adapters,
        readings.load,
    )


def host_delivery(
    writes: HostLocalWrites,
    process: HostProcess,
    home: Path,
    active: set[UUID],
    harness: RuntimeHarnesses,
    sdk: HostSDKServer | None,
    watch: ConversationStreams,
    usage: HostUsageServices,
    turn_start: Callable[[UUID], None] | None = None,
    has_pending_fork: Callable[[UUID], bool] | None = None,
    drain_pending_forks: Callable[[UUID], Awaitable[bool]] | None = None,
    workspaces: Mapping[UUID, Path] | None = None,
    image_cache: MarkdownImageCache | None = None,
) -> tuple[DeliveryService, dict[UUID, Harness], QuiesceGate]:
    del home
    configured_meiva = {agent for agent in active if is_built_in(harness.active_harness(agent))}
    if not active <= harness.settings.keys() | configured_meiva:
        raise RuntimeError("An active agent is missing its configured runtime")

    def meiva_config(agent: UUID) -> MeivaHarnessConfig | None:
        return process.meiva_harness.configs.get(agent)

    driver = MeivaHarnessSessions(
        meiva_config,
        writes,
        clock=process.clock,
        questions=lambda agent: HostQuestions(writes, process.clock.now).read(agent),
        input_context=harness.initial.input_context,
        sdk=sdk if process.config.enable_sdk else None,
    )
    loop = asyncio.get_running_loop()
    quiesce = QuiesceGate(process.clock.now)

    def sender_lookup(agent: UUID) -> SenderLookup | None:
        del agent
        return harness.sender_lookup

    def hosted_context(agent: UUID) -> HostedMemory | None:
        return None if harness.standing_context is None else harness.standing_context(agent)

    def _publish_item(agent: UUID, item: TimelineItemV4) -> None:
        _ = loop.call_soon_threadsafe(watch.publish_upsert, agent, item)

    resolved_image_cache = image_cache if image_cache is not None else MarkdownImageCache()

    def _enrich_item(agent: UUID, item: TimelineItemV4) -> TimelineItemV4:
        workspace = None if workspaces is None else workspaces.get(agent)
        return enrich_item_markdown_images(
            item, workspace=workspace, policy=process.linked_files, cache=resolved_image_cache
        )

    def _publish_delta(agent: UUID, item_id: str, rev: str, delta: str) -> None:
        _ = loop.call_soon_threadsafe(watch.publish_delta, agent, item_id, rev, delta)

    def timeline_changed(agent: UUID) -> None:
        _ = loop.call_soon_threadsafe(watch.changed, agent)

    async def admit(agent: UUID) -> bool:
        # Drain scheduled forks before applying any waiting configure/switch so the child
        # snapshots the exact end-of-turn state of the source agent's current harness.
        if drain_pending_forks is not None and not await drain_pending_forks(agent):
            return False
        if harness.admit_change is not None and not await harness.admit_change(agent):
            return False
        return await drivers.ready(agent)

    def opening_notes(turn: HarnessTurn) -> tuple[object, ...]:
        return tuple(compose_handoff(turn))

    async def previous(agent: UUID) -> PreviousTurn | None:
        def latest() -> ProjectedTurn | None:
            with writes.local_turn_transaction(agent, write=False) as (conn, _):
                return latest_projected_turn(conn)

        turn = await asyncio.to_thread(latest)
        if turn is None:
            return None
        text = (
            None
            if turn.reply_item_id is None
            else await harness.projection.read_latest_reply(agent)
        )
        return PreviousTurn(turn.result, text)

    drivers = build_host_drivers(
        writes,
        harness,
        driver,
        RecordedCallBooks(writes, usage.usage_ledger.prices),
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
        turn_start=turn_start,
        previous_turn=previous,
        publish_item=_publish_item,
        publish_delta=_publish_delta,
        timeline_changed=timeline_changed,
        enrich_item=_enrich_item if workspaces is not None else None,
        admit=admit,
        pending_change=lambda agent: (
            (has_pending_fork is not None and has_pending_fork(agent))
            or harness.store.open_change(agent) is not None
        ),
        holds_turn=lambda agent: (
            (has_pending_fork is not None and has_pending_fork(agent))
            or harness.store.waiting(agent) is not None
        ),
        hands_over=harness.hands_over,
        block_new_claims=quiesce.is_quiescing,
        on_turn_finished=quiesce.notify_turn_finished,
        deploying=quiesce.updating.is_set,
        agent_lock=lambda agent: harness.locks.setdefault(agent, asyncio.Lock()),
        policy=ResidentPolicy(keep_open=process.config.harness_keep_open),
    )
    harness.projection = replace(harness.projection, running_inputs=service.running_inputs)
    harness.store.running = service.busy
    harness.retire_session = service.quiesce
    provider_roster: WatchedDict[UUID, Harness] = WatchedDict(
        writes.changes.mark,
        {
            agent: harness.active_harness(agent) or entry.harness
            for agent, entry in harness.settings.items()
        }.items(),
    )
    for agent in active - provider_roster.keys():
        provider_roster[agent] = DEFAULT_HARNESS
    quiesce.wake_lanes = service.wake_all

    return service, provider_roster, quiesce
