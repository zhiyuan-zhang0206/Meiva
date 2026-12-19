"""Composition of the host delivery service with the external and Meiva Harness drivers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from base.agents.context import HostedContext
from base.agents.history.timeline_item import TimelineItem
from base.api_contracts.agent_contract import DEFAULT_HARNESS, Harness, is_built_in
from base.api_contracts.live_chat import RuntimeDraft, TimelineHead
from base.lm.harness.session import BackgroundItem
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    startup_external_scan,
)
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    LiveReplyReader,
)
from services.agent_runner.agent_host.invocation.external.host_writer_fence import WriterFence
from services.agent_runner.agent_host.invocation.external.meiva_harness import MeivaHarnessDriver
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessOutcomeStatus,
    HarnessTurn,
    HarnessTurnOutcome,
    HostLocalWrites,
    HostScopeCheck,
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
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    read_turn,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnResult,
    ProjectedTurnResult,
    ProjectionGap,
    TurnObservation,
)
from services.agent_runner.agent_host.invocation.provider.reply_stream import VisibleDraft
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile
from services.meiva_harness.record import CheckpointReference

from .delivery import DeliveryService
from .host_process import HostProcess
from .startup import recover_startup


@dataclass(slots=True)
class HostDrivers:
    writes: HostLocalWrites
    harness: RuntimeHarnesses
    meiva: MeivaHarnessDriver
    meiva_config: Callable[[UUID], MeivaHarnessConfig | None]

    def active_harness(self, agent: UUID) -> Harness | None:
        return self.harness.active_harness(agent)

    async def run_turn(
        self,
        request: HarnessTurn,
        *,
        draft: VisibleDraft | None = None,
        on_work_step: Callable[[TimelineItem, int | None], None] | None = None,
    ) -> HarnessTurnOutcome:
        agent = request.agent
        active = self.harness.active_harness(agent)
        if active is not None and is_built_in(active):
            if self.meiva_config(agent) is None:
                return HarnessTurnOutcome(
                    HarnessOutcomeStatus.NOT_SUBMITTED,
                    "meiva",
                    detail="The configured Meiva fallback is unavailable",
                )
            return await self.meiva.run_turn(request, draft=draft, on_work_step=on_work_step)
        return await self.harness.run_turn(request, draft=draft, on_work_step=on_work_step)

    def interrupt(self, agent: UUID) -> bool:
        return self.meiva.interrupt(agent) or self.harness.interrupt(agent)

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        return self.meiva.stopped_work(agent) or self.harness.stopped_work(agent)

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        return self.harness.schedule_work(agent)

    async def quiesce(self, agent: UUID) -> None:
        await self.harness.quiesce_frozen(agent)

    def startup_observations(
        self, agent: UUID, keys: tuple[str, ...]
    ) -> tuple[tuple[TurnObservation, ...], tuple[ProjectionGap, ...]]:
        active = self.harness.active_harness(agent)
        if active is not None and is_built_in(active):
            return tuple(self.meiva.startup_observations(agent, keys)), ()
        profile = self.harness.settings.get(agent)
        if profile is None:
            return (), ()
        sources: list[ExternalRecordSource] = []
        current_home = profile.record_provider_home(profile.harness.value)
        if current_home is not None:
            match profile.harness.value:
                case "claude_code" | "codex" | "antigravity" as harness_name:
                    sources.append(
                        ExternalRecordSource(harness_name, current_home, profile.workspace)
                    )
                case other:
                    raise ValueError(f"Unsupported external record harness: {other!r}")
        handoff = profile.external_handoff
        if (
            handoff is not None
            and handoff.from_provider_home is not None
            and handoff.from_harness != profile.harness.value
        ):
            sources.append(
                ExternalRecordSource(
                    handoff.from_harness,
                    handoff.from_provider_home,
                    profile.workspace,
                )
            )
        observations: list[TurnObservation] = []
        gaps: list[ProjectionGap] = []
        now = self.harness.clock.now()
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            for source in sources:
                scan = startup_external_scan(conn, source, now=now)
                observations.extend(scan.turns)
                gaps.extend(scan.gaps)
        return tuple(observations), tuple(gaps)


def _draft_for(
    watch: LiveChatWatch | None, harness: RuntimeHarnesses
) -> Callable[[HarnessTurn], VisibleDraft | None] | None:
    if watch is None:
        return None

    def draft_for(turn: HarnessTurn) -> VisibleDraft | None:
        active = harness.active_harness(turn.agent)
        if active is None or is_built_in(active):
            return None
        receipt = turn.inbound.receipt
        publish = watch.publish

        def draft(block: int, index: int, text: str) -> None:
            publish(
                receipt.agent,
                RuntimeDraft(inbox_id=str(receipt.inbox_id), block=block, index=index, text=text),
            )

        return draft

    return draft_for


def _live_turn_reply(
    writes: HostLocalWrites,
    harness: RuntimeHarnesses,
    driver: MeivaHarnessDriver,
) -> LiveReplyReader:
    def meiva_live_reply(agent: UUID, result: HostTurnResult) -> str:
        if result.reply_ref != result.evidence_ref:
            raise ValueError("Meiva harness reply requires its committed checkpoint reference")
        reference = CheckpointReference.model_validate_json(result.evidence_ref)
        projected = ProjectedTurnResult(
            harness="meiva",
            session_id=result.session_id,
            provider_turn_id=result.provider_turn_id,
            checkpoint_id=reference.checkpoint_id,
            provider_status=result.provider_status,
        )
        return driver.read_reply(agent, projected, reference.inbox_id)

    async def live_turn_reply(
        agent: UUID,
        inbox_id: int,
        *,
        authorize: HostScopeCheck | None = None,
    ) -> str | None:
        with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (conn, _):
            record = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
        if record is None or record.result is None or record.result.reply_ref is None:
            return None
        result = record.result
        if result.harness == "meiva":
            return await asyncio.to_thread(meiva_live_reply, agent, result)
        return await harness.read_reply(agent, result)

    return live_turn_reply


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

    driver = MeivaHarnessDriver(
        meiva_config,
        writes,
        clock=process.clock,
        questions=lambda agent: HostQuestions(writes, process.clock.now).read(agent),
        label_for=meiva_label,
        sdk=sdk if process.config.enable_sdk else None,
        fence=WriterFence(writes),
        context_meter=harness.initial.context_usage_store,
    )
    drivers = HostDrivers(writes, harness, driver, meiva_config)
    loop = asyncio.get_running_loop()
    quiesce = QuiesceGate(process.clock.now)

    def profiles(agent: UUID, harness_name: str) -> RecordProfile | None:
        if harness_name == "meiva":
            config = meiva_config(agent)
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

    def sender_lookup(agent: UUID) -> SenderLookup | None:
        del agent
        return harness.sender_lookup

    def hosted_context(agent: UUID) -> HostedContext | None:
        return None if harness.standing_context is None else harness.standing_context(agent)

    def timeline_changed(agent: UUID) -> None:
        if watch is not None:
            _ = loop.call_soon_threadsafe(watch.publish, agent, TimelineHead())

    async def admit(agent: UUID) -> bool:
        quota = harness.quota
        active_harness = harness.active_harness(agent)
        if quota is None or active_harness is None:
            return True
        return await quota.admit(agent, active_harness)

    def steering_allowed(agent: UUID) -> bool:
        quota = harness.quota
        active_harness = harness.active_harness(agent)
        return quota is None or active_harness is None or quota.can_steer(agent, active_harness)

    def quota_retry(agent: UUID) -> bool:
        quota = harness.quota
        active_harness = harness.active_harness(agent)
        return (
            quota is not None
            and active_harness is not None
            and quota.can_retry(agent, active_harness)
        )

    def opening_notes(turn: HarnessTurn) -> tuple[object, ...]:
        return tuple(compose_handoff(turn))

    service = DeliveryService(
        writes,
        process.clock,
        drivers,
        profiles=profiles,
        sender_lookup=sender_lookup,
        hosted_context=hosted_context,
        active_handoff=harness.active_handoff,
        opening_notes=opening_notes,
        draft_for=_draft_for(watch, harness),
        timeline_changed=timeline_changed,
        admit=admit,
        steering_allowed=steering_allowed,
        quota_retry=quota_retry,
        quiesce_agent=drivers.quiesce,
        block_new_claims=quiesce.is_quiescing,
        on_turn_finished=quiesce.notify_turn_finished,
        agent_lock=lambda agent: harness.locks.setdefault(agent, asyncio.Lock()),
        prices=usage.usage_ledger.prices,
        observe_turn=usage.observe_delivery_turn,
    )

    harness.live_turn_reply = _live_turn_reply(writes, harness, driver)
    harness.projection = replace(
        harness.projection,
        running_inboxes=service.running_inboxes,
        running_work=service.running_work,
        running_timing=service.running_timing,
    )
    harness.store.running = service.running_inbox
    provider_roster = {
        agent: harness.active_harness(agent) or entry.harness
        for agent, entry in harness.settings.items()
    }
    for agent in active - provider_roster.keys():
        provider_roster[agent] = DEFAULT_HARNESS

    async def startup(agent: UUID) -> None:
        await recover_startup(
            writes,
            process.clock,
            profiles,
            usage.usage_ledger.prices,
            drivers.startup_observations,
            agent,
        )

    return service, provider_roster, quiesce, startup
