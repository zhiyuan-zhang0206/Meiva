"""`meiva/support/packages/skills/skill_tree.py`: built-in skills mount from the code tree, beside user skills.

A built-in folder mounts at the tree root under its own SKILL.md name, whatever the folder is
called; a user skill that takes a built-in's name is refused; a provider root still overrides.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from base.packages.skills.tree import SkillNameCollision, flatten, identifier
from meiva.support.packages.skills import builtin_skill_dirs, scan_tree


def _skill(folder: Path, name: str, body: str = "BODY") -> None:
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} desc. Use when testing.\n---\n\n{body}\n",
        encoding="utf-8",
    )


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    builtins = repo / "meiva_builtins"
    _skill(builtins / "skills" / "practice" / "goal", "goal")
    _skill(builtins / "skills" / "practice" / "goal" / "plan", "plan")
    # A feature whose skills folder is itself one skill (its folder name is not its skill name).
    _skill(builtins / "features" / "memory" / "skills", "meiva-memory")
    _skill(builtins / "features" / "memory" / "skills" / "consolidation", "consolidation")
    # A feature whose skills folder holds one skill per child.
    _skill(builtins / "features" / "fleet" / "skills" / "meiva-fleet", "meiva-fleet")
    _skill(builtins / "features" / "fleet" / "skills" / "report", "report")
    return repo


def test_builtin_dirs_cover_groups_and_both_feature_shapes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    builtins = repo / "meiva_builtins"

    assert builtin_skill_dirs(repo) == [
        builtins / "skills" / "practice" / "goal",
        builtins / "features" / "fleet" / "skills" / "meiva-fleet",
        builtins / "features" / "fleet" / "skills" / "report",
        builtins / "features" / "memory" / "skills",
    ]


def test_builtins_mount_by_skill_name_and_user_skills_beside_them(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    user = tmp_path / "home" / "skills"
    _skill(user / "mine", "mine")

    skills = {
        identifier(s): s["path"] for s in flatten(scan_tree(builtin_skill_dirs(repo), user, ()))
    }

    memory = repo / "meiva_builtins" / "features" / "memory" / "skills"
    assert skills == {
        "goal": str(repo / "meiva_builtins" / "skills" / "practice" / "goal"),
        "goal:plan": str(repo / "meiva_builtins" / "skills" / "practice" / "goal" / "plan"),
        "meiva-fleet": str(
            repo / "meiva_builtins" / "features" / "fleet" / "skills" / "meiva-fleet"
        ),
        "report": str(repo / "meiva_builtins" / "features" / "fleet" / "skills" / "report"),
        "meiva-memory": str(memory),
        "meiva-memory:consolidation": str(memory / "consolidation"),
        "mine": str(user / "mine"),
    }


def test_a_user_skill_with_a_builtin_name_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    user = tmp_path / "home" / "skills"
    _skill(user / "meiva_memory", "meiva-memory", body="a stale copy")

    with pytest.raises(SkillNameCollision, match="meiva_memory"):
        scan_tree(builtin_skill_dirs(repo), user, ())


def test_a_provider_root_overrides_a_builtin(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    project = tmp_path / "project" / ".agents" / "skills"
    _skill(project / "goal", "goal", body="the project's own")

    tree = scan_tree(builtin_skill_dirs(repo), tmp_path / "no-user-skills", (project,))

    (goal,) = [s for s in flatten(tree) if identifier(s) == "goal"]
    assert goal["path"] == str(project / "goal")
