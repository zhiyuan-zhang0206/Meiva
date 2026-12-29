"""The skills an Agent's settings select, read from the Host's skill catalog."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from base.agents.prompt.capabilities import recall_candidates
from base.agents.prompt.recall.skill_questions import RecallCandidate
from base.agents.prompt.sdk_scope import disabled_by_sdk_config
from base.agents.prompt.skill_selection import (
    SkillView,
    indexed_skill_identifiers,
    resolve_prompt_skills,
)
from base.host.env.agent_slices import Prompt
from base.log import logger
from base.packages.skills.indexing import names_under
from base.packages.skills.names import skill_md_path
from base.packages.skills.tree import target

_PRELOADED_FRAMING = (
    "Each section below contains a skill's complete SKILL.md. "
    "Follow these instructions as standing guidance; you do not need to reload "
    "these bodies. Read any supporting files referenced by a skill, which lie "
    "beside its path, with {file_tool}."
)


def _view(
    prompt: Prompt, meiva_home: Path, show: Callable[[Path], str], *, workspace: Path
) -> SkillView:
    disabled = prompt.sdk_disable
    return SkillView(
        prompt.skills_to_inject_into_system_prompt,
        prompt.skills_to_expand_at_start,
        disabled,
        ()
        if disabled_by_sdk_config("skills", disabled)
        else tuple(names_under(meiva_home, show=show, workspace=workspace, provider_roots=())),
    )


def offerable_skills(
    prompt: Prompt, meiva_home: Path, *, workspace: Path, show: Callable[[Path], str]
) -> list[RecallCandidate]:
    return recall_candidates(_view(prompt, meiva_home, show, workspace=workspace))


def indexed_skills(
    prompt: Prompt, meiva_home: Path, *, workspace: Path, show: Callable[[Path], str]
) -> frozenset[str]:
    return frozenset(
        indexed_skill_identifiers(_view(prompt, meiva_home, show, workspace=workspace))
    )


def preloaded_skills_text(
    prompt: Prompt,
    meiva_home: Path,
    *,
    workspace: Path,
    show: Callable[[Path], str],
    file_tool: str,
) -> str | None:
    if not prompt.skills_to_expand_at_start:
        return None
    view = _view(prompt, meiva_home, show, workspace=workspace)
    selection = resolve_prompt_skills(view.expand, view)
    for name in selection.unresolved:
        logger.warning("skills_to_expand_at_start: skill {!r} not found, skipping", name)
    sections: list[str] = []
    for skill in selection.skills:
        path = Path(skill["path"]) / "SKILL.md"
        try:
            body = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning("[preloaded-skills] {} is unreadable ({}), skipping", path, exc)
            continue
        shown = skill_md_path(skill["shown_path"])
        sections.append(f"## meiva.skills.{target(skill)}\n\nPath: {shown}\n\n{body}")
    if not sections:
        return None
    return _PRELOADED_FRAMING.format(file_tool=file_tool) + "\n\n" + "\n\n---\n\n".join(sections)
