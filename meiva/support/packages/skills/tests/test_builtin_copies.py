"""`builtin_copies.py`: what a converge writes, replaces, keeps and removes in a skills directory."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from meiva.support.packages.skills import MANIFEST_NAME, builtin_skills, converge_skills
from meiva.support.packages.skills.builtin_copies import SkillsSyncReport


def _skill(folder: Path, name: str, body: str = "body\n") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    _ = (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n{body}")
    return folder


def _release(root: Path) -> Path:
    """A code tree that ships `meiva-guide` (with a nested skill), `meiva-workflow` and `meiva-memory`."""
    builtins = root / "meiva_builtins"
    guide = _skill(builtins / "skills" / "platform" / "meiva-guide", "meiva-guide")
    _ = _skill(guide / "deploy", "deploy")
    _ = _skill(builtins / "skills" / "practice" / "meiva-workflow", "meiva-workflow")
    _ = _skill(builtins / "features" / "memory" / "skills", "meiva-memory")
    return root


def _guide(release: Path) -> Path:
    return release / "meiva_builtins" / "skills" / "platform" / "meiva-guide"


class _Home:
    """`$MEIVA_HOME/skills` and the backups folder beside it, converged as a starting Host does."""

    def __init__(self, root: Path) -> None:
        self.skills = root / "skills"
        self.backups = root / "backups"

    def start(self, release: Path) -> SkillsSyncReport:
        return converge_skills(
            self.skills, builtin_skills(release), backup_for=lambda name: self.backups / name
        )

    def files(self) -> dict[str, str]:
        """Every file of the skill folders, bookkeeping left out."""
        return _files(self.skills)

    def owned(self) -> set[str]:
        return set(_Manifest.model_validate_json((self.skills / MANIFEST_NAME).read_bytes()).skills)


class _Manifest(BaseModel):
    skills: dict[str, str]


def _files(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): path.read_text()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.startswith(".meiva-skills.")
    }


@pytest.fixture
def home(tmp_path: Path) -> _Home:
    return _Home(tmp_path / "home")


@pytest.fixture
def release(tmp_path: Path) -> Path:
    return _release(tmp_path / "v1")


def _shipped(release: Path) -> dict[str, str]:
    return {
        f"{skill.name}/{rel}": text
        for skill in builtin_skills(release).values()
        for rel, text in _files(skill.source).items()
    }


def test_every_builtin_is_installed_by_name_and_a_second_start_writes_nothing(
    home: _Home, release: Path
) -> None:
    report = home.start(release)

    assert report.written == ["meiva-guide", "meiva-memory", "meiva-workflow"]
    assert home.files() == _shipped(release)
    manifest = (home.skills / MANIFEST_NAME).stat().st_mtime_ns
    again = home.start(release)
    assert (again.written, again.removed, again.preserved, again.backups) == ([], [], [], [])
    assert (home.skills / MANIFEST_NAME).stat().st_mtime_ns == manifest


def test_another_release_leaves_none_of_the_previous_ones_files_in_either_direction(
    home: _Home, release: Path, tmp_path: Path
) -> None:
    newer = _release(tmp_path / "v2")
    shutil.rmtree(_guide(newer) / "deploy")
    _ = _skill(_guide(newer) / "operations", "operations")
    _ = _skill(_guide(newer), "meiva-guide", "v2\n")
    shutil.rmtree(newer / "meiva_builtins" / "skills" / "practice" / "meiva-workflow")
    _ = _skill(newer / "meiva_builtins" / "skills" / "practice" / "meiva-new", "meiva-new")

    for running in (release, newer, release):
        report = home.start(running)
        assert home.files() == _shipped(running)
        assert home.owned() == set(builtin_skills(running))
        assert report.backups == []


def test_the_users_own_entries_are_never_written_or_removed(
    home: _Home, release: Path, tmp_path: Path
) -> None:
    _ = _skill(home.skills / "my-skill", "my-skill", "mine\n")
    _ = _skill(home.skills / "meiva-guide", "meiva-guide", "my own guide\n")
    linked = _skill(tmp_path / "elsewhere", "meiva-workflow", "linked\n")
    (home.skills / "meiva-workflow").symlink_to(linked)
    # What earlier installers left behind looks like staging, but is not this writer's.
    for leftover in (".meiva-memory.new", ".meiva-memory.prev"):
        _ = _skill(home.skills / leftover, "meiva-memory", "old install\n")
    before = home.files()

    report = home.start(release)

    assert report.preserved == ["meiva-guide", "meiva-workflow"]
    assert report.written == ["meiva-memory"]
    assert home.owned() == {"meiva-memory"}
    assert before.items() <= home.files().items()
    assert (home.skills / "meiva-workflow").is_symlink()


def test_an_edited_copy_is_backed_up_and_replaced(home: _Home, release: Path) -> None:
    _ = home.start(release)
    edited = home.skills / "meiva-guide"
    _ = (edited / "SKILL.md").write_text("my edit")
    _ = (edited / "note.md").write_text("my note")

    report = home.start(release)

    assert report.backups == [home.backups / "meiva-guide"]
    kept = _files(home.backups / "meiva-guide")
    assert (kept["SKILL.md"], kept["note.md"]) == ("my edit", "my note")
    assert home.files() == _shipped(release)


def test_an_edited_copy_of_a_retired_builtin_is_backed_up_and_removed(
    home: _Home, release: Path
) -> None:
    _ = home.start(release)
    _ = (home.skills / "meiva-workflow" / "SKILL.md").write_text("my edit")
    shutil.rmtree(release / "meiva_builtins" / "skills" / "practice" / "meiva-workflow")

    report = home.start(release)

    assert (report.removed, report.backups) == (
        ["meiva-workflow"],
        [home.backups / "meiva-workflow"],
    )
    assert _files(home.backups) == {"meiva-workflow/SKILL.md": "my edit"}
    assert not (home.skills / "meiva-workflow").exists()


def test_running_a_skills_scripts_is_not_an_edit(home: _Home, release: Path) -> None:
    _ = home.start(release)
    cache = home.skills / "meiva-guide" / "scripts" / "__pycache__"
    cache.mkdir(parents=True)
    _ = (cache / "tool.cpython-312.pyc").write_bytes(b"\0")

    report = home.start(release)

    assert (report.written, report.backups) == ([], [])


def test_a_start_cut_short_leaves_whole_skills_and_the_next_one_finishes(
    home: _Home, release: Path, tmp_path: Path
) -> None:
    _ = home.start(release)
    newer = _release(tmp_path / "v2")
    _ = _skill(_guide(newer), "meiva-guide", "v2\n")
    _ = _skill(newer / "meiva_builtins" / "features" / "memory" / "skills", "meiva-memory", "v2\n")
    builtins, old, new = builtin_skills(newer), _shipped(release), _shipped(newer)
    # The copy of the second skill fails half way, as it does on a full disk.
    broken = builtins["meiva-memory"].source / "zz-unreadable"
    broken.symlink_to(tmp_path / "nowhere")

    with pytest.raises(OSError, match="zz-unreadable"):
        _ = converge_skills(home.skills, builtins, backup_for=lambda name: home.backups / name)

    assert home.files() == {
        rel: (new if rel.startswith("meiva-guide/") else old)[rel] for rel in old
    }

    broken.unlink()
    report = home.start(newer)
    assert home.files() == _shipped(newer)
    assert (report.written, report.backups) == (["meiva-memory"], [])


def test_an_unreadable_manifest_fails_without_writing(home: _Home, release: Path) -> None:
    home.skills.mkdir(parents=True)
    _ = (home.skills / MANIFEST_NAME).write_text('{"format": 99}')

    with pytest.raises(ValidationError):
        _ = home.start(release)
    assert home.files() == {}
