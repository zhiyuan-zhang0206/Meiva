import asyncio
from datetime import datetime

from langchain_core.messages import HumanMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from meiva.input_composer.compose import turn_guidance
from meiva.input_composer.prompt.note_text import RuntimeSelection
from meiva.input_composer.skill_context import external_skill_recall
from meiva.input_composer.startup import external_startup
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnInput
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig


async def compose_external_context(
    request: HostTurnInput,
    config: HostHarnessConfig,
    raw: str,
    source: str,
    *,
    machine: str,
    fresh_session: bool,
    history: tuple[str, ...],
    prompted: set[str] | None,
    now: datetime,
    inputs: TimestampPolicy,
) -> list[HumanMessage]:
    agent = request.inbound.receipt.agent
    label, alias = (None, None) if request.sender_lookup is None else request.sender_lookup(agent)
    notes = (
        await asyncio.to_thread(
            external_startup,
            agent=agent,
            label=label or config.label,
            machine=machine,
            runtime=RuntimeSelection(
                config.harness.value, config.model or "provider default", config.reasoning_effort
            ),
            workspace=config.workspace,
            home=config.meiva_home,
            environ=config.environ,
            settings=config.input_settings,
            now=now,
            inputs=inputs,
        )
        if fresh_session
        else []
    )
    if fresh_session:
        notes.insert(
            0,
            turn_guidance(now=now, inputs=inputs, include_visibility=config.input_settings is None),
        )
    if prompted is not None and config.input_settings is not None and config.meiva_home is not None:
        recall = await external_skill_recall(
            raw,
            source,
            history=history,
            prompted=prompted,
            agent_id=alias,
            harness=config.harness,
            settings=config.input_settings,
            home=config.meiva_home,
            environ=config.environ,
            now=now,
            inputs=inputs,
        )
        if recall is not None:
            notes.append(recall.note)
            prompted.update(recall.identifiers)
    return notes
