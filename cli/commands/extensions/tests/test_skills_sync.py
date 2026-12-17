"""skills converge: repo and built-in feature skills land in the single `~/.meiva/skills/` load dir.

Uses a synthetic repo tree and `unit_home` isolation; asserts the disk copy and the scanner
visibility agree. There is no install registry: every top-level directory of the load dir loads.
"""

from pathlib import Path

import pytest

import meiva.skills as skills_mod
from cli.commands.extensions.skill_tree import contains_skill_md, preserved_subpaths, tree_hash
from cli.commands.extensions.skills_sync import converge_skills, iter_sources
from cli.commands.extensions.tests.support.source_bindings import PROD_ELSEWHERE, prod_home_is
from meiva.sdk_surface.tests.context_home import context_over_unit_home as context_over_unit_home


def _write_skill(root: Path, dirname: str, name: str | None = None, body: str = "# B\n") -> Path:
    d = root / dirname
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name or dirname}\ndescription: d\n---\n\n{body}", encoding="utf-8"
    )
    return d


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """A synthetic source tree: one repo skill + one built-in feature skill."""
    repo = tmp_path / "repo"
    _write_skill(repo / "meiva_builtins" / "skills", "goal")
    _write_skill(repo / "meiva_builtins" / "features" / "superpowers" / "skills", "brainstorming")
    return repo


def _loaded_names() -> set[str]:
    return {s["name"] for s in skills_mod.names()}


# ─── first converge / idempotence ──────────────────────────────────────────


def test_first_converge_copies_and_surfaces(unit_home: Path, fake_repo: Path) -> None:
    result = converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)
    assert sorted(result.copied) == ["goal", "meiva_superpowers"]
    assert result.warnings == []

    assert (unit_home / "skills" / "goal" / "SKILL.md").is_file()
    assert (unit_home / "skills" / "meiva_superpowers" / "brainstorming" / "SKILL.md").is_file()
    assert _loaded_names() == {"goal", "brainstorming"}


def test_second_converge_is_noop(unit_home: Path, fake_repo: Path) -> None:
    converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)
    result = converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)
    assert result.copied == []
    assert sorted(result.unchanged) == ["goal", "meiva_superpowers"]


def test_grouped_repo_skill_converges_flat(unit_home: Path, fake_repo: Path) -> None:
    """A skill inside a source-tree group (a folder with no SKILL.md of its own) lands under
    its own name, so the group never reaches the skill's identity."""
    skills = fake_repo / "meiva_builtins" / "skills"
    (skills / "coordination").mkdir()
    (skills / "goal").rename(skills / "coordination" / "goal")

    result = converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)

    assert "goal" in result.copied
    assert (unit_home / "skills" / "goal" / "SKILL.md").is_file()
    assert not (unit_home / "skills" / "coordination").exists()


# ─── existing copies are never touched ─────────────────────────────────────


def test_source_change_and_user_edit_are_untouched_by_converge(
    unit_home: Path, fake_repo: Path
) -> None:
    converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)
    copy = unit_home / "skills" / "goal" / "SKILL.md"
    edited = copy.read_text(encoding="utf-8") + "\nmy edit\n"
    copy.write_text(edited, encoding="utf-8")
    (fake_repo / "meiva_builtins" / "skills" / "goal" / "SKILL.md").write_text(
        "---\nname: goal\ndescription: d2\n---\n\nnew content\n", encoding="utf-8"
    )

    result = converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)

    assert "goal" in result.unchanged
    assert copy.read_text(encoding="utf-8") == edited


def test_a_removed_source_leaves_its_copy(unit_home: Path, fake_repo: Path) -> None:
    converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)
    (fake_repo / "meiva_builtins" / "skills" / "goal" / "SKILL.md").unlink()
    (fake_repo / "meiva_builtins" / "skills" / "goal").rmdir()

    converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)

    assert (unit_home / "skills" / "goal" / "SKILL.md").is_file()


def test_a_hand_placed_dir_loads_without_registration(unit_home: Path, fake_repo: Path) -> None:
    converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)
    _write_skill(unit_home / "skills", "mine")
    assert "mine" in _loaded_names()


def test_staging_residue_dirs_never_load(unit_home: Path, fake_repo: Path) -> None:
    converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)
    _write_skill(unit_home / "skills", ".goal.new", name="goal-staged")
    assert "goal-staged" not in _loaded_names()


def test_preserved_subtrees_are_ignored_by_the_tree_hash(unit_home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo-ws"
    _write_skill(repo / "meiva_builtins" / "skills", "rss-pack")
    converge_skills(repo, unit_home, PROD_ELSEWHERE)
    copy = unit_home / "skills" / "rss-pack"
    adapter = copy / "people"
    adapter.mkdir()
    (adapter / "SKILL.md").write_text("---\nname: people\ndescription: l\n---\n", encoding="utf-8")
    assert tree_hash(copy) != tree_hash(repo / "meiva_builtins" / "skills" / "rss-pack")

    (adapter / ".preserved").touch()
    skip = preserved_subpaths(copy)
    assert skip == {("people",)}
    assert tree_hash(copy, skip_subtrees=skip) == tree_hash(
        repo / "meiva_builtins" / "skills" / "rss-pack"
    )


def test_contains_skill_md_any_depth(tmp_path: Path) -> None:
    """The skill-bearing-tree predicate sees nested-only trees and ignores SKILL.md-less dirs."""
    nested = tmp_path / "nested"
    (nested / "pr").mkdir(parents=True)
    (nested / "pr" / "SKILL.md").write_text("---\nname: pr\ndescription: d\n---\n")
    assert contains_skill_md(nested)
    assert contains_skill_md(nested / "pr")

    empty = tmp_path / "empty"
    empty.mkdir()
    assert not contains_skill_md(empty)


# ─── sources ───────────────────────────────────────────────────────────────


def _agents_repo(tmp_path: Path) -> Path:
    """A repo carrying one builtin skill, one .agents project skill, and a symlinked builtin
    mirror inside .agents/skills (the real-world shape)."""
    repo = tmp_path / "repo-agents"
    _write_skill(repo / "meiva_builtins" / "skills", "builtin-a")
    _write_skill(repo / ".agents" / "skills", "project-x")
    (repo / ".agents" / "skills" / "builtin-a").symlink_to(
        repo / "meiva_builtins" / "skills" / "builtin-a", target_is_directory=True
    )
    return repo


def test_agents_project_skills_not_converged(unit_home: Path, tmp_path: Path) -> None:
    """Kernel-contributor project skills reach agents only through the project-local mount,
    never through the fleet-wide load dir."""
    repo = _agents_repo(tmp_path)
    result = converge_skills(repo, unit_home, PROD_ELSEWHERE)
    assert sorted(result.copied) == ["builtin-a"]
    assert not any("already provided" in w for w in result.warnings)
    assert not (unit_home / "skills" / "project-x").exists()


def test_cross_source_same_key_conflict_is_reported_not_duplicated(
    unit_home: Path, fake_repo: Path
) -> None:
    """A repo skill `meiva-bar/` and a feature skill `meiva_bar/` fold to one key: converge reports
    the conflict instead of landing both."""
    _write_skill(fake_repo / "meiva_builtins" / "skills", "meiva-bar")
    _write_skill(fake_repo / "meiva_builtins" / "features" / "bar" / "skills", "sub")
    result = converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)
    assert any("already provided" in w for w in result.warnings)
    landed = [
        d.name for d in (unit_home / "skills").iterdir() if d.name in ("meiva-bar", "meiva_bar")
    ]
    assert landed == ["meiva-bar"]


def test_home_plugin_dirs_are_not_a_source(unit_home: Path, fake_repo: Path) -> None:
    """`$MEIVA_HOME/plugins/` is not a skill source: only the repo's built-in dirs are."""
    _write_skill(unit_home / "plugins" / "third-party" / "skills", "extra")

    sources, _conflicts = iter_sources(fake_repo)

    assert {s.name for s in sources} == {"goal", "meiva_superpowers"}
    result = converge_skills(fake_repo, unit_home, PROD_ELSEWHERE)
    assert "third-party" not in result.copied


# ─── worktree source bound ─────────────────────────────────────────────────


def test_worktree_repo_refused_for_default_home(unit_home: Path, tmp_path: Path) -> None:
    """A worktree checkout's sources must never sync into the prod home's load dir."""
    repo = tmp_path / "repo" / ".worktrees" / "meiva-9999-task"
    _write_skill(repo / "meiva_builtins" / "skills", "goal")
    with pytest.raises(RuntimeError, match="worktree"):
        converge_skills(repo, unit_home, prod_home_is(unit_home))
    assert not (unit_home / "skills" / "goal").exists()


def test_worktree_repo_allowed_for_dev_home(unit_home: Path, tmp_path: Path) -> None:
    """A dev worktree cluster owns its own home, so syncing its checkout into it stays allowed."""
    repo = tmp_path / "repo" / ".worktrees" / "meiva-9999-task"
    _write_skill(repo / "meiva_builtins" / "skills", "goal")
    dev_home = tmp_path / "dev-home"
    result = converge_skills(repo, dev_home, PROD_ELSEWHERE)
    assert result.copied == ["goal"]
    assert (dev_home / "skills" / "goal" / "SKILL.md").is_file()


def test_worktree_refusal_overridable_by_the_operator(unit_home: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo" / ".worktrees" / "meiva-9999-task"
    _write_skill(repo / "meiva_builtins" / "skills", "goal")
    result = converge_skills(repo, unit_home, prod_home_is(unit_home, allow_worktree=True))
    assert result.copied == ["goal"]


def test_a_checkout_that_is_not_a_worktree_syncs_into_the_default_home(
    unit_home: Path, tmp_path: Path
) -> None:
    repo = tmp_path / "main-checkout"
    _write_skill(repo / "meiva_builtins" / "skills", "goal")
    result = converge_skills(repo, unit_home, prod_home_is(unit_home))
    assert result.copied == ["goal"]
