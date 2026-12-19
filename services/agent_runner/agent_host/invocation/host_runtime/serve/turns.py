import asyncio
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import (
    DEFAULT_HARNESS,
    Harness,
    is_built_in,
)
from base.api_contracts.live_chat import RuntimeDraft, TimelineHead

from ...external.host_writer_fence import WriterFence
from ...external.meiva_harness import MeivaHarnessDriver
from ...external.meiva_harness_config import MeivaHarnessConfig
from ...host_local import HostLocalWrites
from ...host_turn import HostTurnExecutor
from ...host_turn_types import HostTurnInput, HostTurnNotSubmittedError, HostTurnResult
from ..interactions.activity import HostUsageServices
from ..interactions.questions import HostQuestions
from ..interactions.runtime_overrides import RuntimeHarnesses, compose_handoff
from ..peer.agent_label import shown_labels
from ..peer.live_chat import LiveChatWatch
from ..quiesce import QuiesceGate
from ..sdk.host_sdk import HostSDKServer
from .host_process import HostProcess


def host_turns(
    writes: HostLocalWrites,
    process: HostProcess,
    home: Path,
    active: set[UUID],
    harness: RuntimeHarnesses,
    sdk: HostSDKServer | None,
    watch: LiveChatWatch | None,
    usage: HostUsageServices,
) -> tuple[HostTurnExecutor, dict[UUID, Harness], QuiesceGate]:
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

    async def execute(request: HostTurnInput) -> HostTurnResult:
        agent = request.inbound.receipt.agent
        request = replace(
            request,
            sender_lookup=harness.sender_lookup,
            opening_notes=compose_handoff(request),
            hosted_context=None
            if harness.standing_context is None
            else harness.standing_context(agent),
        )
        if is_built_in(harness.active_harness(agent)):
            if meiva_config(agent) is None:
                raise HostTurnNotSubmittedError("The configured Meiva fallback is unavailable")
            return await driver.run_turn(request)
        if watch is None:
            return await harness.run_turn(request)
        receipt = request.inbound.receipt
        publish = watch.publish

        def draft(block: int, index: int, text: str) -> None:
            publish(
                receipt.agent,
                RuntimeDraft(inbox_id=str(receipt.inbox_id), block=block, index=index, text=text),
            )

        return await harness.run_turn(
            request,
            draft=draft,
            on_work_step=lambda: timeline_changed(receipt.agent),
        )

    async def read_reply(agent: UUID, result: HostTurnResult) -> str:
        if is_built_in(result.harness):
            return await asyncio.to_thread(driver.read_reply, agent, result)
        return await harness.read_reply(agent, result)

    def consumed_inputs(
        agent: UUID, previous: HostTurnResult | None, keys: tuple[str, ...]
    ) -> frozenset[str] | None:
        found = driver.consumed_inputs(agent, previous, keys)
        return found if found is not None else harness.consumed_inputs(agent, previous, keys)

    def prove_completion(
        agent: UUID, previous: HostTurnResult | None, key: str
    ) -> HostTurnResult | None:
        if driver.configured(agent) or (previous is not None and previous.harness == "meiva"):
            return driver.prove_completion(agent, previous, key)
        return harness.prove_startup_completion(agent, previous, key)

    def interrupt(agent: UUID) -> bool:
        return driver.interrupt(agent) or harness.interrupt(agent)

    def stopped_work(agent: UUID) -> tuple[str, ...]:
        return driver.stopped_work(agent) or harness.stopped_work(agent)

    loop = asyncio.get_running_loop()

    def timeline_changed(agent: UUID) -> None:
        if watch is not None:
            _ = loop.call_soon_threadsafe(watch.publish, agent, TimelineHead())

    quiesce = QuiesceGate(process.clock.now)
    turns = HostTurnExecutor(
        writes,
        execute,
        process.clock.now,
        resolve_reply=read_reply,
        resolve_work_steps=harness.read_work_steps,
        resolve_input_timestamp=harness.read_input_timestamp,
        interrupt=interrupt,
        stopped_work=stopped_work,
        consumed_inputs=consumed_inputs,
        active_handoff=harness.active_handoff,
        quota_retry=harness.quota_retry,
        admit_steering=harness.quota_steering_allowed,
        isolate_writer=harness.isolate_writer,
        isolate_startup_writer=harness.isolate_startup_writer,
        prove_completion=prove_completion,
        on_timeline_head=timeline_changed,
        observe_activity=usage.observe_turn,
        block_new_claims=quiesce.is_quiescing,
        on_turn_finished=quiesce.notify_turn_finished,
    )
    harness.turns = turns
    provider_roster = {
        agent: harness.active_harness(agent) or entry.harness
        for agent, entry in harness.settings.items()
    }
    for agent in active - provider_roster.keys():
        provider_roster[agent] = DEFAULT_HARNESS
    return turns, provider_roster, quiesce
