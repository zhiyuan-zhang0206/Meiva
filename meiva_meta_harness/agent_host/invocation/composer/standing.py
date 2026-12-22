# meiva:note
# The standing context of one context window: everything an Agent is told before its first input and
# again after each compaction. MMH builds it for every harness it drives, so its content does not
# depend on which harness runs the Agent or on whether Meiva Harness is installed.
# meiva:link docs/decisions/agents/context/recall/2026-12-22-mmh-owns-standing-context-and-recall.md
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.compose import note, turn_guidance
from base.agents.prompt.note_text import (
    RuntimeSelection,
    Workspace,
    agent_id_text,
    timezone_text,
    workspace_display,
)
from base.agents.prompt.profile import INPUT_PROFILES
from base.agents.to_user.limits import to_user_limits_from_agent
from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.api_contracts.harness.values import NoteTag
from base.api_contracts.host.host_capability_wire import BornAncestor
from base.host.env.agent_slices import AgentSlices
from base.lm.system_note import context_window_note, unwrap_system_note
from meiva.support.notes.external_notes import project_skills_note
from meiva.support.to_user.document import read_document

from ..host_local import HarnessTurn
from ..provider.prompt_settings import AgentProfile
from .guidelines import startup_guidelines
from .memory_notes import inherited_text, personal_index_text, shared_index_text
from .skills import indexed_skills, preloaded_skills_text


async def standing_notes(
    turn: HarnessTurn,
    config: AgentProfile,
    *,
    node: str,
    now: datetime,
    inputs: TimestampPolicy,
) -> list[str]:
    """The standing notes of a new context window, in reading order."""
    ancestors = () if turn.hosted_context is None else turn.hosted_context.ancestors()
    label, alias = (None, None) if turn.sender_lookup is None else turn.sender_lookup(turn.agent)
    agent = partial(_agent_text, turn, config, node, label or config.label, alias)
    return await asyncio.to_thread(_compose, turn, config, ancestors, agent, now, inputs)


async def window_note(
    turn: HarnessTurn,
    config: AgentProfile,
    revision: int,
    *,
    node: str,
    now: datetime,
    inputs: TimestampPolicy,
) -> str:
    """The standing context as the lead text of an input; `revision` counts compactions."""
    notes = await standing_notes(turn, config, node=node, now=now, inputs=inputs)
    if not revision:
        return "\n\n".join(notes)
    return context_window_note(
        revision,
        "The harness compacted its context. The following is your standing MMH context "
        "for the new window. Continue your current work.\n\n"
        + "\n\n".join(map(unwrap_system_note, notes)),
    )


def _compose(
    turn: HarnessTurn,
    config: AgentProfile,
    ancestors: tuple[tuple[BornAncestor, Path | None], ...],
    agent_text: Callable[[], str],
    now: datetime,
    inputs: TimestampPolicy,
) -> list[str]:
    slices = config.settings.slices
    memory = turn.hosted_context
    zone = timezone_text(inputs.timezone, now.astimezone(ZoneInfo(inputs.timezone)))
    texts: tuple[tuple[str | None, NoteTag], ...] = (
        (startup_guidelines(slices, harness=config.harness, model=config.model), NoteTag.CONTEXT),
        (zone, NoteTag.TIMEZONE),
        (None if memory is None else shared_index_text(memory, slices), NoteTag.MEMORY),
        (agent_text(), NoteTag.AGENT_ID),
        (
            None if memory is None else personal_index_text(config.workspace, slices),
            NoteTag.AGENT_MEMORY,
        ),
        (
            None if memory is None else inherited_text(memory, ancestors, slices),
            NoteTag.INHERITED_MEMORY,
        ),
        (
            preloaded_skills_text(
                slices.prompt,
                config.meiva_home,
                file_tool=INPUT_PROFILES[config.harness].file_tool,
            ),
            NoteTag.PRELOADED_SKILLS,
        ),
    )
    notes: list[OpeningNote] = [turn_guidance(now=now, inputs=inputs)]
    notes.extend(note(text, tag, now=now, inputs=inputs) for text, tag in texts if text)
    # Meiva Harness lists these skills in its own capability index already.
    indexed = (
        indexed_skills(slices.prompt, config.meiva_home)
        if config.harness is Harness.MEIVA
        else frozenset[str]()
    )
    project = project_skills_note(
        config.workspace, config.harness, now=now, inputs=inputs, indexed=indexed
    )
    if project is not None:
        notes.append(project)
    return [item.text for item in notes]


def _agent_text(
    turn: HarnessTurn,
    config: AgentProfile,
    node: str,
    label: str | None,
    alias: int | None,
) -> str:
    return agent_id_text(
        turn.agent,
        alias=alias,
        label=label,
        machine=node,
        workspace=_workspace(config, config.settings.slices),
        runtime=RuntimeSelection(
            config.harness.value, config.model or "provider default", config.reasoning_effort
        ),
    )


def _workspace(config: AgentProfile, slices: AgentSlices) -> Workspace:
    if not slices.read("agent", "workspace_in_system_prompt"):
        return Workspace(str(config.workspace), None, None)
    display = workspace_display(config.workspace, config.user_home)
    try:
        document = read_document(config.workspace, limits=to_user_limits_from_agent(slices))
    except (OSError, ValueError) as exc:
        return Workspace(display, None, str(exc))
    return Workspace(display, document.content, None)
