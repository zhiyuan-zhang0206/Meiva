from __future__ import annotations

import shutil
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import BaseModel

from base.api_contracts.agent_contract import Harness
from meiva.support.packages.skills import MANIFEST_NAME, builtin_skills, converge_skills
from meiva_meta_harness.agent_host.invocation.external.harness_skills import (
    SkillCopies,
    SkillsNotCopiedError,
    harness_skills_root,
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


_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _copies(tmp_path: Path, *, account: Path | None = None) -> SkillCopies:
    """Of the account's installed Host when `account` is given: Claude Code's home is known then,
    Codex's is not."""

    def provider_home(harness: Harness) -> Path:
        assert account is not None
        return account / f".{harness.value}" if harness is not Harness.ANTIGRAVITY else account

    return SkillCopies(
        builtin_skills(_repo(tmp_path)),
        tmp_path / "home",
        lambda: _NOW,
        None if account is None else provider_home,
    )


def test_a_harness_without_a_home_is_left_alone_until_it_has_one(tmp_path: Path) -> None:
    account = tmp_path / "account"
    account.mkdir()
    copies = _copies(tmp_path, account=account)
    copies.check()
    copies.prepare(Harness.ANTIGRAVITY, account)
    assert list(account.iterdir()) == []

    (account / ".gemini").mkdir()
    copies.prepare(Harness.ANTIGRAVITY, account)
    root = account / ".gemini" / "config" / "skills"
    assert root == harness_skills_root(Harness.ANTIGRAVITY, account)
    assert (root / "meiva-guide" / "SKILL.md").is_file()


def test_only_the_installed_host_writes_the_skills_of_a_cli(tmp_path: Path) -> None:
    account = tmp_path / "account"
    (account / ".gemini").mkdir(parents=True)
    copies = _copies(tmp_path)
    copies.check()
    copies.prepare(Harness.ANTIGRAVITY, account)
    assert list((account / ".gemini").iterdir()) == []
    assert (tmp_path / "home" / "skills" / "meiva-guide" / "SKILL.md").is_file()


def test_a_host_start_names_what_it_kept_and_what_it_backed_up(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "home"
    mine = _skill(home / "skills" / "meiva-fleet", "meiva-fleet", "mine\n")
    copies = _copies(tmp_path)
    copies.check()
    guide = home / "skills" / "meiva-guide" / "SKILL.md"
    _ = guide.write_text("an edit")
    caplog.clear()

    # A Host that runs leaves alone what is being edited; the next start replaces it.
    copies.check()
    assert guide.read_text() == "an edit" and caplog.records == []
    replace(copies).check()

    backup = home / "backups" / "skills" / "meiva-guide-20260102T030405000000Z"
    assert (backup / "SKILL.md").read_text() == "an edit"
    assert (mine / "SKILL.md").read_text().endswith("mine\n")
    edited, kept = (r.getMessage() for r in caplog.records if r.levelname == "WARNING")
    assert str(backup) in edited
    assert "meiva-fleet" in kept and str(home / "skills") in kept


def test_a_copy_that_fails_or_goes_away_is_named_and_made_again(tmp_path: Path) -> None:
    account = tmp_path / "account"
    (account / ".gemini").mkdir(parents=True)
    copies, home = _copies(tmp_path, account=account), tmp_path / "home" / "skills"
    home.parent.mkdir()
    _ = home.write_text("not a directory")
    with pytest.raises(SkillsNotCopiedError, match=str(home)):
        copies.check()
    # One that fails holds up no other.
    other = harness_skills_root(Harness.ANTIGRAVITY, account)
    assert (other / "meiva-guide" / "SKILL.md").is_file()

    home.unlink()
    copies.check()
    assert (home / "meiva-guide" / "SKILL.md").is_file()

    shutil.rmtree(other)
    with pytest.raises(SkillsNotCopiedError, match="are not in"):
        copies.check()
    copies.check()
    assert (other / "meiva-guide" / "SKILL.md").is_file()
