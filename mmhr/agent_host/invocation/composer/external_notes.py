"""Provider-independent notes for an external harness."""

from collections.abc import Callable, Set
from pathlib import Path

from base.agents.prompt.profile import INPUT_PROFILES
from base.agents.prompt.recall.skill_questions import index_entry
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.packages.skills.indexing import project_skill_roots, skills_in
from base.packages.skills.names import skill_md_path
from base.packages.skills.tree import identifier, target


def project_skills_text(
    workspace: Path,
    harness: Harness,
    *,
    show: Callable[[Path], str],
    indexed: Set[str] = frozenset(),
) -> str | None:
    skills = [
        skill
        for skill in skills_in(project_skill_roots(workspace), show=show)
        if identifier(skill) not in indexed
    ]
    if not skills:
        return None
    entries = [
        index_entry(
            target(skill),
            " ".join(skill["description"].split()),
            skill_md=skill_md_path(skill["shown_path"]),
        )
        for skill in skills
    ]
    file_tool = INPUT_PROFILES[harness].file_tool
    return f"Read the relevant SKILL.md with {file_tool} before using a skill.\n\n" + "\n".join(
        entries
    )
