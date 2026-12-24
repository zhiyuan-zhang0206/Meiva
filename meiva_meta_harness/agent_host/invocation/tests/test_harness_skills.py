from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import BaseModel

from base.api_contracts.agent_contract import Harness
from meiva.support.packages.skills import MANIFEST_NAME, builtin_skills, converge_skills
from meiva_meta_harness.agent_host.invocation.external.harness_skills import (
    HarnessSkills,
    harness_skills_root,
    write_home_skills,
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


def test_converge_never_touches_entries_meiva_does_not_own(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = tmp_path / "skills"
    _ = _skill(root / "my-skill", "my-skill", "mine\n")
    elsewhere = _skill(tmp_path / "elsewhere" / "meiva-guide", "meiva-guide", "linked\n")
    (root / "meiva-guide").symlink_to(elsewhere)
    _ = _skill(root / "meiva-workflow", "someone-else", "theirs\n")

    report = converge_skills(root, builtin_skills(repo))

    assert report.preserved == ["meiva-guide", "meiva-workflow"]
    assert (root / "my-skill" / "SKILL.md").read_text().endswith("mine\n")
    assert (root / "meiva-guide").is_symlink()
    assert (root / "meiva-workflow" / "SKILL.md").read_text().endswith("theirs\n")
    assert set(_owned(root)) == {"meiva-memory", "meiva-fleet"}


def test_converge_adopts_an_unowned_copy_of_a_builtin(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = tmp_path / "skills"
    _ = _skill(root / "meiva-guide", "meiva-guide", "older copy\n")

    report = converge_skills(root, builtin_skills(repo))

    assert "meiva-guide" in report.written
    assert (root / "meiva-guide" / "deploy" / "SKILL.md").read_text() == "nested"


def test_a_changed_builtin_replaces_an_edited_copy_in_a_cli_directory(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = tmp_path / "skills"
    _ = converge_skills(root, builtin_skills(repo))
    _ = (root / "meiva-guide" / "SKILL.md").write_text("an edit")
    assert converge_skills(root, builtin_skills(repo)).written == []

    guide = repo / "meiva_builtins" / "skills" / "platform" / "meiva-guide"
    _ = (guide / "deploy" / "SKILL.md").write_text("v2")

    assert converge_skills(root, builtin_skills(repo)).written == ["meiva-guide"]
    assert (root / "meiva-guide" / "SKILL.md").read_text().endswith("body\n")


def test_a_harness_without_a_home_is_left_alone(tmp_path: Path) -> None:
    skills = HarnessSkills(builtin_skills(_repo(tmp_path)))
    user_home = tmp_path / "user"
    user_home.mkdir()

    skills.prepare(Harness.ANTIGRAVITY, user_home)
    assert not (user_home / ".gemini").exists()

    (user_home / ".gemini").mkdir()
    skills.prepare(Harness.ANTIGRAVITY, user_home)
    root = user_home / ".gemini" / "config" / "skills"
    assert root == harness_skills_root(Harness.ANTIGRAVITY, user_home)
    assert (root / "meiva-guide" / "SKILL.md").is_file()


def test_only_the_installed_host_has_cli_skills_to_write(tmp_path: Path) -> None:
    repo, account = _repo(tmp_path), tmp_path / "account"
    builtins = builtin_skills(repo)

    installed = HarnessSkills.of_install(
        builtins, repo, meiva_home=account / ".meiva", user_home=account
    )

    assert installed is not None
    assert installed.builtins == builtins
    scratch = tmp_path / "scratch"
    assert HarnessSkills.of_install(builtins, repo, meiva_home=scratch, user_home=account) is None


_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_a_host_start_names_what_it_kept_and_what_it_backed_up(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    home, builtins = tmp_path / "home", builtin_skills(_repo(tmp_path))
    mine = _skill(home / "skills" / "meiva-fleet", "meiva-fleet", "mine\n")
    write_home_skills(builtins, meiva_home=home, now=_NOW)
    _ = (home / "skills" / "meiva-guide" / "SKILL.md").write_text("an edit")

    caplog.clear()
    write_home_skills(builtins, meiva_home=home, now=_NOW)

    backup = home / "backups" / "skills" / "meiva-guide-20260102T030405000000Z"
    assert (backup / "SKILL.md").read_text() == "an edit"
    assert (mine / "SKILL.md").read_text().endswith("mine\n")
    edited, kept = (r.getMessage() for r in caplog.records if r.levelname == "WARNING")
    assert str(backup) in edited
    assert "meiva-fleet" in kept and str(home / "skills") in kept


def test_a_failed_write_is_logged_and_the_host_goes_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _ = (home / "skills").write_text("not a directory")

    write_home_skills(builtin_skills(_repo(tmp_path)), meiva_home=home, now=_NOW)

    (record,) = caplog.records
    assert record.levelname == "ERROR" and str(home / "skills") in record.getMessage()
