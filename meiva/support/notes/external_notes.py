"""Provider-independent notes for an external harness."""

from collections.abc import Set
from datetime import datetime
from pathlib import Path

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.compose import note
from base.agents.prompt.profile import INPUT_PROFILES
from base.agents.prompt.recall.skill_questions import index_entry
from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.api_contracts.harness.values import NoteTag
from base.packages.skills.tree import identifier, target
from meiva.support.packages.skills import project_skill_roots, skills_in


def project_skills_note(
    workspace: Path,
    harness: Harness,
    *,
    now: datetime,
    inputs: TimestampPolicy,
    indexed: Set[str] = frozenset(),
) -> OpeningNote | None:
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
