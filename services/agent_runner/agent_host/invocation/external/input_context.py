import asyncio
from datetime import datetime
from pathlib import Path

from langchain_core.messages import HumanMessage

from base.agents.context import MeivaContext
from base.agents.context.identity import AgentIdentity
from base.agents.messages.kwargs import NoteTag
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock import Clock
from base.cluster.machine import MachineFacts
from base.lm.harness import HarnessInput, ImageBlock
from base.lm.system_note import context_window_note, unwrap_system_note
from base.paths.host_home import host_home
from meiva.input_composer.compose import note, text_input, turn_guidance
from meiva.input_composer.prompt.note_text import RuntimeSelection
from meiva.input_composer.skill_context import external_skill_recall
from meiva.input_composer.startup import external_startup
from services.agent_runner.agent_host.invocation.host_local import (
    ExternalHarnessHandoff,
    HarnessTurn,
)
from services.agent_runner.agent_host.invocation.provider.session_config import HostHarnessConfig


async def compose_external_context(
    request: HarnessTurn,
    config: HostHarnessConfig,
    raw: str,
    source: str,
    *,
    host_name: str,
    clock: Clock,
    fresh_session: bool,
    history: tuple[str, ...],
    prompted: set[str] | None,
    now: datetime,
    inputs: TimestampPolicy,
) -> list[HumanMessage]:
    agent = request.agent
    _, alias = (None, None) if request.sender_lookup is None else request.sender_lookup(agent)
    notes = (
        await compose_external_window(
            request, config, host_name=host_name, clock=clock, inputs=inputs
        )
        if fresh_session
        else []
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


async def compose_external_window(
    request: HarnessTurn,
    config: HostHarnessConfig,
    *,
    host_name: str,
    clock: Clock,
    inputs: TimestampPolicy,
) -> list[HumanMessage]:
    agent = request.agent
    label, alias = (None, None) if request.sender_lookup is None else request.sender_lookup(agent)
    context = None
    hosted = request.hosted_context
    settings = config.input_settings
    if hosted is not None and settings is not None:
        context = MeivaContext(
            agent=settings.slices,
            catalog=settings.catalog,
            provider_keys=settings.keys,
            clock_factory=lambda: clock,
            identity=AgentIdentity(alias, owns_loop=True),
            machine=MachineFacts.of(name=host_name, role="agent-runner"),
            meiva_home=config.meiva_home,
            host_home=host_home(config.environ, user_home=Path(config.environ["HOME"])),
            user_home=Path(config.environ["HOME"]),
            environ=config.environ,
            harness=config.harness,
            hosted_context=hosted,
            extensions=hosted.extensions,
        )
    now = clock.now()
    notes = await asyncio.to_thread(
        external_startup,
        agent=agent,
        label=label or config.label,
        machine=host_name,
        runtime=RuntimeSelection(
            config.harness.value, config.model or "provider default", config.reasoning_effort
        ),
        workspace=config.workspace,
        home=config.meiva_home,
        environ=config.environ,
        settings=settings,
        now=now,
        inputs=inputs,
        context=context,
    )
    framing = turn_guidance(now=now, inputs=inputs, include_visibility=settings is None)
    return [framing, *notes]


async def render_external_window(
    request: HarnessTurn,
    config: HostHarnessConfig,
    revision: int,
    *,
    host_name: str,
    clock: Clock,
    inputs: TimestampPolicy,
) -> str:
    notes = await compose_external_window(
        request, config, host_name=host_name, clock=clock, inputs=inputs
    )
    if not revision:
        return text_input(notes, "")
    standing = "\n\n".join(unwrap_system_note(message.text) for message in notes)
    return context_window_note(
        revision,
        "The harness compacted its context. The following is your standing MMH context "
        "for the new window. Continue your current work.\n\n" + standing,
    )


def host_input(
    key: str,
    content: str,
    *,
    images: tuple[ImageBlock, ...],
    policy: TimestampPolicy,
    now: datetime,
    notes: list[HumanMessage],
    opening: tuple[HumanMessage, ...],
    handoff_context: str | None = None,
    steps_context: str | None = None,
) -> HarnessInput:
    if handoff_context is not None:
        notes.append(note(handoff_context, NoteTag.HARNESS_SWITCH, now=now, inputs=policy))
    if steps_context is not None:
        notes.append(note(steps_context, NoteTag.CONTEXT, now=now, inputs=policy))
    return HarnessInput.of(key, text_input((*opening, *notes), content), images)


def external_handoff_context(handoff: ExternalHarnessHandoff) -> str:
    who = "the same Agent" if handoff.alias is None else f"Agent #{handoff.alias}"
    return f"Continue as {who} in a new provider session. Use the existing workspace and memory for any background needed by the new request below. Earlier turns are already recorded. Do not repeat them."
