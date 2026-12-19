from collections.abc import Mapping, Set
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from langchain_core.messages import HumanMessage

from base.agents.context import MeivaContext
from base.agents.context.extensions import EMPTY
from base.agents.messages.kwargs import NoteTag
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.to_user import to_user_limits_from_agent
from base.api_contracts.agent_contract import Harness
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.packages.skills import project_skill_roots
from base.packages.skills.tree import identifier, target
from meiva.skills import skills_in

from .compose import note
from .profile import INPUT_PROFILES
from .prompt.context_notes import (
    RANK_AGENT_ID,
    RANK_PRELOADED_SKILLS,
    RANK_TIMEZONE,
    configured_skills_note,
    external_context_notes,
    workspace_facts,
)
from .prompt.note_text import RuntimeSelection, Workspace, agent_id_text, timezone_text
from .prompt.system_prompt import portable_startup_guidelines
from .recall.skill_questions import index_entry


@dataclass(frozen=True, slots=True)
class ComposerSettings:
    slices: AgentSlices
    catalog: ModelCatalog
    keys: ProviderKeys


def project_skills_note(
    workspace: Path,
    harness: Harness,
    *,
    now: datetime,
    inputs: TimestampPolicy,
    indexed: Set[str] = frozenset(),
) -> HumanMessage | None:
    skills = [
        skill
        for skill in skills_in(project_skill_roots(workspace))
        if identifier(skill) not in indexed
    ]
    if not skills:
        return None
    entries = [
        index_entry(
            target(skill),
            " ".join(skill["description"].split()),
            skill_md=str(Path(skill["path"]) / "SKILL.md"),
        )
        for skill in skills
    ]
    file_tool = INPUT_PROFILES[harness].file_tool
    return note(
        f"Project skills. Read the relevant SKILL.md with {file_tool} before using a skill.\n\n"
        + "\n".join(entries),
        NoteTag.PROJECT_SKILLS,
        now=now,
        inputs=inputs,
    )


def external_startup(
    *,
    agent: UUID,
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
            note(
                timezone_text(inputs.timezone, now.astimezone(ZoneInfo(inputs.timezone))),
                NoteTag.TIMEZONE,
                now=now,
                inputs=inputs,
            ),
        ),
        (
            RANK_AGENT_ID,
            note(
                agent_id_text(
                    agent, label=label, machine=machine, workspace=facts, runtime=runtime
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
        result.append(note(guidance, NoteTag.CONTEXT, now=now, inputs=inputs))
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
        result.append(project)
    return result
