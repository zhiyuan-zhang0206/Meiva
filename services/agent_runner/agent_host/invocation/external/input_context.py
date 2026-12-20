"""Prepare provider-neutral external prompt text and dispatch MH-backed recall."""

import asyncio
from datetime import datetime
from pathlib import Path
from subprocess import SubprocessError
from zoneinfo import ZoneInfo

from base.agents.messages.envelope import sender_class
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.jsonl import PromptFacts, PromptResult, RecallPrompt, RenderPrompt
from base.api_contracts.harness.values import NoteTag
from base.clock import Clock
from base.lm.system_note import context_window_note, unwrap_system_note
from base.log import logger
from meiva.input_composer.compose import note, turn_guidance
from meiva.input_composer.external_notes import project_skills_note
from meiva.input_composer.prompt.note_text import (
    RuntimeSelection,
    Workspace,
    agent_id_text,
    timezone_text,
)
from meiva.sdk_surface.harness_cli import request_harness
from services.agent_runner.agent_host.invocation.host_local import (
    ExternalHarnessHandoff,
    HarnessTurn,
)
from services.agent_runner.agent_host.invocation.provider.session_config import HostHarnessConfig

from .meiva_harness import hosted_context_frame
from .meiva_harness_config import resolved_settings


def _facts(
    request: HarnessTurn,
    config: HostHarnessConfig,
    host_name: str,
    now: datetime,
    inputs: TimestampPolicy,
) -> PromptFacts:
    label, alias = (
        (None, None) if request.sender_lookup is None else request.sender_lookup(request.agent)
    )
    settings = config.input_settings
    if settings is None or config.meiva_home is None:
        raise ValueError("MH prompt requires resolved settings and Meiva home")
    return PromptFacts(
        agent=request.agent,
        alias=alias,
        label=label or config.label,
        node=host_name,
        harness=config.harness,
        model=config.model or "provider default",
        effort=config.reasoning_effort,
        workspace=config.workspace,
        meiva_home=config.meiva_home,
        host_home=settings.host_home,
        user_home=Path(config.environ["HOME"]),
        settings=resolved_settings(settings.slices),
        hosted_context=hosted_context_frame(request.hosted_context),
        now=now,
        timezone=inputs.timezone,
        timestamps_enabled=inputs.timestamps_enabled,
    )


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
) -> list[str]:
    notes = (
        await compose_external_window(
            request, config, host_name=host_name, clock=clock, inputs=inputs
        )
        if fresh_session
        else []
    )
    settings = config.input_settings
    if prompted is None or settings is None or config.meiva_home is None:
        return notes
    recall = settings.slices.skill_recall
    origin = sender_class(source)
    if not recall.skill_recall_enabled or not (
        origin == "user"
        or source.startswith("schedule:")
        or (origin == "agent" and recall.skill_recall_peer_messages)
    ):
        return notes
    query = RecallPrompt(
        version=2,
        type="recall",
        facts=_facts(request, config, host_name, now, inputs),
        text=raw,
        source=source,
        history=history,
        prompted=tuple(sorted(prompted)),
        credentials_file=settings.credentials_file,
        credentials_uid=settings.credentials_uid,
    )
    try:
        result = await asyncio.to_thread(
            request_harness,
            settings.executable,
            settings.environment,
            query,
            PromptResult,
            command="--prompt",
            timeout=recall.skill_recall_deadline_seconds
            + recall.skill_recall_peer_gate_deadline_seconds,
        )
    except (OSError, SubprocessError, ValueError) as error:
        logger.warning("Meiva Harness skill recall unavailable ({})", type(error).__name__)
    else:
        notes.extend(result.notes)
        prompted.update(result.identifiers)
    return notes


async def compose_external_window(
    request: HarnessTurn,
    config: HostHarnessConfig,
    *,
    host_name: str,
    clock: Clock,
    inputs: TimestampPolicy,
) -> list[str]:
    now = clock.now()
    settings = config.input_settings
    framing = turn_guidance(now=now, inputs=inputs, include_visibility=settings is None).text
    if settings is not None:
        result = await asyncio.to_thread(
            request_harness,
            settings.executable,
            settings.environment,
            RenderPrompt(
                version=2,
                type="render_prompt",
                facts=_facts(request, config, host_name, now, inputs),
            ),
            PromptResult,
            command="--prompt",
            timeout=15,
        )
        return [framing, *result.notes]
    label = None if request.sender_lookup is None else request.sender_lookup(request.agent)[0]
    facts = agent_id_text(
        request.agent,
        label=label or config.label,
        machine=host_name,
        workspace=Workspace(str(config.workspace), None, None),
        runtime=RuntimeSelection(
            config.harness.value, config.model or "provider default", config.reasoning_effort
        ),
    )
    notes = [
        framing,
        note(
            timezone_text(inputs.timezone, now.astimezone(ZoneInfo(inputs.timezone))),
            NoteTag.TIMEZONE,
            now=now,
            inputs=inputs,
        ).text,
        note(facts, NoteTag.AGENT_ID, now=now, inputs=inputs).text,
    ]
    project = await asyncio.to_thread(
        project_skills_note, config.workspace, config.harness, now=now, inputs=inputs
    )
    if project is not None:
        notes.append(project.text)
    return notes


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
        return "\n\n".join(notes)
    standing = "\n\n".join(map(unwrap_system_note, notes))
    return context_window_note(
        revision,
        "The harness compacted its context. The following is your standing MMH context "
        "for the new window. Continue your current work.\n\n" + standing,
    )


def external_handoff_context(handoff: ExternalHarnessHandoff) -> str:
    who = "the same Agent" if handoff.alias is None else f"Agent #{handoff.alias}"
    return f"Continue as {who} in a new provider session. Use the existing workspace and memory for any background needed by the new request below. Earlier turns are already recorded. Do not repeat them."
