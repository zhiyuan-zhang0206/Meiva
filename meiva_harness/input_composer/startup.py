from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from langchain_core.messages import HumanMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.compose import note as plain_note
from base.agents.prompt.note_text import RuntimeSelection, Workspace, agent_id_text, timezone_text
from base.agents.to_user.limits import to_user_limits_from_agent
from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.values import NoteTag
from base.host.env.agent_slices import AgentSlices
from base.lm.provider_keys import ProviderKeys
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import EMPTY
from meiva.support.notes.external_notes import project_skills_note
from meiva_harness.lm.catalog import ModelCatalog

from .message import opening_note_message
from .prompt.context_notes import (
    RANK_AGENT_ID,
    RANK_PRELOADED_SKILLS,
    RANK_TIMEZONE,
    configured_skills_note,
    external_context_notes,
    workspace_facts,
)
from .prompt.system_prompt import portable_startup_guidelines


@dataclass(frozen=True, slots=True)
class ComposerSettings:
    slices: AgentSlices
    catalog: ModelCatalog
    keys: ProviderKeys


def _note(text: str, tag: NoteTag, *, now: datetime, inputs: TimestampPolicy) -> HumanMessage:
    return opening_note_message(plain_note(text, tag, now=now, inputs=inputs))


def external_startup(
    *,
    agent: UUID,
    alias: int | None,
    label: str | None,
    machine: str,
    runtime: RuntimeSelection,
    workspace: Path,
    home: Path | None,
    environ: Mapping[str, str],
    settings: ComposerSettings | None,
    now: datetime,
    inputs: TimestampPolicy,
    context: MeivaContext | None = None,
) -> list[HumanMessage]:
    harness = Harness(runtime.harness)
    facts = Workspace(str(workspace), None, None)
    if settings is not None and settings.slices.read("agent", "workspace_in_system_prompt"):
        facts = workspace_facts(
            workspace, Path(environ["HOME"]), limits=to_user_limits_from_agent(settings.slices)
        )
    framework = [
        (
            RANK_TIMEZONE,
            _note(
                timezone_text(inputs.timezone, now.astimezone(ZoneInfo(inputs.timezone))),
                NoteTag.TIMEZONE,
                now=now,
                inputs=inputs,
            ),
        ),
        (
            RANK_AGENT_ID,
            _note(
                agent_id_text(
                    agent,
                    alias=alias,
                    label=label,
                    machine=machine,
                    workspace=facts,
                    runtime=runtime,
                ),
                NoteTag.AGENT_ID,
                now=now,
                inputs=inputs,
            ),
        ),
    ]
    result: list[HumanMessage] = []
    if settings is not None:
        extensions = EMPTY if context is None else context.feature_registry()
        guidance = portable_startup_guidelines(
            settings.slices, settings.catalog, harness, extensions
        )
        result.append(_note(guidance, NoteTag.CONTEXT, now=now, inputs=inputs))
        if home is not None:
            preloaded = configured_skills_note(
                settings.slices.prompt,
                home=home,
                environ=environ,
                harness=harness,
                inputs=inputs,
                created_at=now,
            )
            if preloaded is not None:
                framework.append((RANK_PRELOADED_SKILLS, preloaded))
    result.extend(
        (message for _, message in framework)
        if context is None
        else external_context_notes(context, framework)
    )
    project = project_skills_note(workspace, harness, now=now, inputs=inputs)
    if project is not None:
        result.append(opening_note_message(project))
    return result
