import asyncio
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import (
    DEFAULT_HARNESS,
    Harness,
    HarnessAdapterKind,
    harness_adapter_facts,
)
from base.api_contracts.live_chat import RuntimeDraft, TimelineHead

from ...host_local import HostLocalWrites
from ...host_turn import HostTurnExecutor
from ...host_turn_types import HostTurnInput, HostTurnNotSubmittedError, HostTurnResult
from ..interactions.activity import HostUsageServices
from ..interactions.runtime_overrides import RuntimeHarnesses, compose_handoff
from ..peer.live_chat import LiveChatWatch
from ..quiesce import QuiesceGate
from ..sdk.host_sdk import HostSDKServer
from .host_process import HostProcess, MeivaHarnessTurn


def _is_built_in(harness: Harness | None) -> bool:
    return (
        harness is not None and harness_adapter_facts(harness).kind is HarnessAdapterKind.BUILT_IN
    )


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
    native = {agent: graph for agent, graph in process.native.items() if agent in active}
    configured_native = {agent for agent in active if _is_built_in(harness.active_harness(agent))}
    if not active <= harness.settings.keys() | configured_native:
        raise RuntimeError("An active agent is missing its configured runtime")

    def native_graph(agent: UUID) -> MeivaHarnessTurn | None:
        if not _is_built_in(harness.active_harness(agent)):
            return None
        fallback = process.native_fallbacks
        return (None if fallback is None else fallback.graphs.get(agent)) or native.get(agent)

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
        graph = native_graph(request.inbound.receipt.agent)
        if graph is None:
            if _is_built_in(harness.active_harness(request.inbound.receipt.agent)):
                raise HostTurnNotSubmittedError("The configured Meiva fallback is unavailable")
            if watch is None:
                return await harness.run_turn(request)
            receipt = request.inbound.receipt
            publish = watch.publish

            def draft(block: int, index: int, text: str) -> None:
                publish(
                    receipt.agent,
                    RuntimeDraft(
                        inbox_id=str(receipt.inbox_id), block=block, index=index, text=text
                    ),
                )

            return await harness.run_turn(
                request,
                draft=draft,
                on_work_step=lambda: timeline_changed(receipt.agent),
            )
        return await graph.execute(
            turns,
            request,
            home=home,
            clock=process.clock,
            sdk=sdk if process.config.enable_sdk else None,
        )

    async def read_reply(agent: UUID, result: HostTurnResult) -> str:
        if harness_adapter_facts(result.harness).kind is HarnessAdapterKind.BUILT_IN:
            from services.agent_runner.agent_host.invocation.host_native import (
                read_native_host_reply,
            )

            return await asyncio.to_thread(read_native_host_reply, writes, agent, result)
        return await harness.read_reply(agent, result)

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
        cooperative_cancel=lambda agent: native_graph(agent) is not None,
        interrupt=harness.interrupt,
        stopped_work=harness.stopped_work,
        consumed_inputs=harness.consumed_inputs,
        active_handoff=harness.active_handoff,
        quota_retry=harness.quota_retry,
        admit_steering=harness.quota_steering_allowed,
        isolate_writer=harness.isolate_writer,
        isolate_startup_writer=harness.isolate_startup_writer,
        prove_completion=harness.prove_startup_completion,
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
