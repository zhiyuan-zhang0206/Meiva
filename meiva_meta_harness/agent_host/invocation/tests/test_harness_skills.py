from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from base.api_contracts.agent_contract import Harness
from base.paths import repo_root
from meiva_meta_harness.agent_host.invocation.external.harness_skills import (
    MANIFEST_NAME,
    HarnessSkills,
    builtin_skills,
    converge_harness_skills,
    harness_skills_root,
    sync_harness_home,
)


def _skill(root: Path, name: str, body: str = "body\n") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _ = (root / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n{body}")
    return root


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    builtins = repo / "meiva_builtins"
    _ = _skill(builtins / "skills" / "platform" / "meiva-guide", "meiva-guide")
    (builtins / "skills" / "platform" / "meiva-guide" / "deploy").mkdir()
    _ = (builtins / "skills" / "platform" / "meiva-guide" / "deploy" / "SKILL.md").write_text(
        "nested"
    )
    _ = _skill(builtins / "skills" / "practice" / "meiva-workflow", "meiva-workflow")
    _ = _skill(builtins / "features" / "memory" / "skills", "meiva-memory")
    _ = _skill(builtins / "features" / "fleet" / "skills" / "meiva-fleet", "meiva-fleet")
    return repo


class _Manifest(BaseModel):
    skills: dict[str, str]


def _owned(skills_root: Path) -> dict[str, str]:
    return _Manifest.model_validate_json((skills_root / MANIFEST_NAME).read_bytes()).skills


def test_the_shipped_tree_names_every_builtin_skill_once() -> None:
    skills = builtin_skills(repo_root())
    assert {"meiva-guide", "meiva-workflow", "meiva-memory", "meiva-fleet"} <= set(skills)


def test_converge_installs_every_builtin_and_records_ownership(tmp_path: Path) -> None:
    builtins = builtin_skills(_repo(tmp_path))
    root = tmp_path / "home" / ".claude" / "skills"

    report = converge_harness_skills(root, builtins)

    assert set(report.written) == {"meiva-guide", "meiva-workflow", "meiva-memory", "meiva-fleet"}
    assert (root / "meiva-guide" / "deploy" / "SKILL.md").read_text() == "nested"
    assert set(_owned(root)) == set(builtins)
    again = converge_harness_skills(root, builtins)
    assert (again.written, again.removed, again.preserved) == ((), (), ())


def test_converge_never_touches_entries_meiva_does_not_own(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = tmp_path / "skills"
    _ = _skill(root / "my-skill", "my-skill", "mine\n")
    elsewhere = _skill(tmp_path / "elsewhere" / "meiva-guide", "meiva-guide", "linked\n")
    (root / "meiva-guide").symlink_to(elsewhere)
    _ = _skill(root / "meiva-workflow", "someone-else", "theirs\n")

    report = converge_harness_skills(root, builtin_skills(repo))

    assert set(report.preserved) == {"meiva-guide", "meiva-workflow"}
    assert (root / "my-skill" / "SKILL.md").read_text().endswith("mine\n")
    assert (root / "meiva-guide").is_symlink()
    assert (root / "meiva-workflow" / "SKILL.md").read_text().endswith("theirs\n")
    assert set(_owned(root)) == {"meiva-memory", "meiva-fleet"}


def test_converge_adopts_an_unowned_copy_of_a_builtin(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = tmp_path / "skills"
    _ = _skill(root / "meiva-guide", "meiva-guide", "older copy\n")

    report = converge_harness_skills(root, builtin_skills(repo))

    assert "meiva-guide" in report.written
    assert (root / "meiva-guide" / "deploy" / "SKILL.md").read_text() == "nested"


def test_converge_updates_owned_copies_and_removes_retired_ones(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = tmp_path / "skills"
    _ = converge_harness_skills(root, builtin_skills(repo))
    guide = repo / "meiva_builtins" / "skills" / "platform" / "meiva-guide"
    _ = (guide / "deploy" / "SKILL.md").write_text("v2")
    retired = repo / "meiva_builtins" / "skills" / "practice" / "meiva-workflow"
    for path in sorted(retired.rglob("*"), reverse=True):
        path.unlink()
    retired.rmdir()

    report = converge_harness_skills(root, builtin_skills(repo))

    assert report.written == ("meiva-guide",)
    assert report.removed == ("meiva-workflow",)
    assert (root / "meiva-guide" / "deploy" / "SKILL.md").read_text() == "v2"
    assert not (root / "meiva-workflow").exists()
    assert not list(root.glob(".*.meiva-*"))


def test_an_unreadable_manifest_fails_without_writing(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    _ = (root / MANIFEST_NAME).write_text('{"format": 99}')

    with pytest.raises(ValidationError):
        _ = converge_harness_skills(root, builtin_skills(_repo(tmp_path)))
    assert sorted(p.name for p in root.iterdir()) == [MANIFEST_NAME]


def test_a_harness_without_a_home_is_left_alone(tmp_path: Path) -> None:
    builtins = builtin_skills(_repo(tmp_path))
    user_home = tmp_path / "user"
    user_home.mkdir()

    assert sync_harness_home(Harness.ANTIGRAVITY, user_home, builtins) is None
    assert not (user_home / ".gemini").exists()

    (user_home / ".gemini").mkdir()
    report = sync_harness_home(Harness.ANTIGRAVITY, user_home, builtins)
    assert report is not None
    assert report.skills_root == harness_skills_root(Harness.ANTIGRAVITY, user_home)
    assert (user_home / ".gemini" / "config" / "skills" / "meiva-guide" / "SKILL.md").is_file()


def test_only_the_installed_host_has_skills_to_write(tmp_path: Path) -> None:
    repo, account = _repo(tmp_path), tmp_path / "account"

    installed = HarnessSkills.of_install(repo, meiva_home=account / ".meiva", user_home=account)

    assert installed is not None
    assert installed.builtins == builtin_skills(repo)
    scratch = tmp_path / "scratch"
    assert HarnessSkills.of_install(repo, meiva_home=scratch, user_home=account) is None
