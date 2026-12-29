"""`meiva/support/packages/skills/skill_tree.py`: the skill tree of a home a Host has started on.

The Host copies the built-in skills into the home's skills folder, where the user's own lie too. A
user skill whose name folds to a built-in's is refused; a provider root still overrides.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

from base.agents.prompt.profile import display_path
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.packages.skills.tree import flatten, identifier
from meiva.support.packages.skills import (
    MANIFEST_NAME,
    BuiltinSkillsNotInstalledError,
    builtin_skills,
    converge_skills,
    scan_tree,
)


def _skill(folder: Path, name: str, body: str = "BODY") -> None:
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} desc. Use when testing.\n---\n\n{body}\n",
        encoding="utf-8",
    )


@pytest.fixture
def skills(tmp_path: Path) -> Path:
    """The skills folder of `~/.meiva` after a Host start, `~` being `tmp_path / "home"`."""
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
    skills = tmp_path / "home" / ".meiva" / "skills"
    _ = converge_skills(skills, builtin_skills(repo))
    return skills


def _shown(skills: Path, *provider_roots: Path) -> dict[str, str]:
    tree = scan_tree(
        skills,
        provider_roots,
        show=partial(display_path, home=skills.parent.parent, harness=Harness.MEIVA),
    )
    return {identifier(s): s["shown_path"] for s in flatten(tree)}


_BUILTINS = {
    "goal": "~/.meiva/skills/goal",
    "goal:plan": "~/.meiva/skills/goal/plan",
    "meiva-fleet": "~/.meiva/skills/meiva-fleet",
    "report": "~/.meiva/skills/report",
    "meiva-memory": "~/.meiva/skills/meiva-memory",
    "meiva-memory:consolidation": "~/.meiva/skills/meiva-memory/consolidation",
}


def test_builtins_and_user_skills_load_once_from_the_skills_folder(skills: Path) -> None:
    _skill(skills / "mine", "mine")

    assert _shown(skills) == {**_BUILTINS, "mine": "~/.meiva/skills/mine"}


def test_a_home_no_host_has_started_on_says_so(tmp_path: Path) -> None:
    _skill(tmp_path / "skills" / "mine", "mine")

    with pytest.raises(BuiltinSkillsNotInstalledError, match="Start this home's Host once"):
        _ = _shown(tmp_path / "skills")


def test_a_damaged_manifest_is_named_with_the_way_out(skills: Path) -> None:
    _ = (skills / MANIFEST_NAME).write_text("", encoding="utf-8")

    with pytest.raises(BuiltinSkillsNotInstalledError, match=r"is damaged.*restart the Host"):
        _ = _shown(skills)


@pytest.mark.parametrize("folder", ["meiva_memory", "a-group/goal"])
def test_a_user_copy_of_a_builtin_elsewhere_in_the_folder_never_replaces_it(
    skills: Path, folder: str
) -> None:
    source = skills / ("goal" if folder.endswith("goal") else "meiva-memory") / "SKILL.md"
    (skills / folder).mkdir(parents=True)
    _ = (skills / folder / "SKILL.md").write_bytes(source.read_bytes())

    assert _shown(skills) == _BUILTINS


def test_a_user_skill_whose_name_folds_to_a_builtins_is_skipped(
    skills: Path, caplog: pytest.LogCaptureFixture
) -> None:
    copy = skills / "meiva_memory"
    _skill(copy, "meiva-memory", body="a stale copy")

    caplog.clear()
    assert _shown(skills) == _BUILTINS
    (warning,) = caplog.messages
    assert str(copy) in warning and str(skills / "meiva-memory") in warning


def _not_utf8(folder: Path) -> None:
    _skill(folder, folder.name)
    with (folder / "SKILL.md").open("ab") as file:
        file.write(b"\xff\xfe")


def _another_name(folder: Path) -> None:
    _skill(folder, "something-else")


@pytest.mark.parametrize("write", [_not_utf8, _another_name])
def test_one_bad_skill_leaves_the_others(
    skills: Path, caplog: pytest.LogCaptureFixture, write: Callable[[Path], None]
) -> None:
    _skill(skills / "good", "good")
    write(skills / "bad")

    caplog.clear()
    assert _shown(skills) == {**_BUILTINS, "good": "~/.meiva/skills/good"}
    (warning,) = caplog.messages
    assert str(skills / "bad" / "SKILL.md") in warning


def test_a_provider_root_overrides_a_builtin(skills: Path, tmp_path: Path) -> None:
    project = tmp_path / "project" / ".agents" / "skills"
    _skill(project / "goal", "goal", body="the project's own")

    assert _shown(skills, project)["goal"] == str(project / "goal")
