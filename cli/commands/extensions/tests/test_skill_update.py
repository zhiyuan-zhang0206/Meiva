"""`meiva skill update` — the explicit update of the built-in skills in the load dir.

Converge only lands missing copies; `skill update` replaces an existing copy with its source.
A locally edited copy is replaced, and the replacement is reported (local copies are derived
state). Subtrees a local adapter protects with a `.preserved` marker ride along.
"""

from pathlib import Path

import pytest

from cli.commands.extensions.skill import cmd_skill_update
from cli.commands.extensions.tests.support.source_bindings import PROD_ELSEWHERE, prod_home_is


def _write_skill(root: Path, dirname: str, body: str = "# B\n") -> Path:
    d = root / dirname
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {dirname}\ndescription: d\n---\n\n{body}", encoding="utf-8"
    )
    return d


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Synthetic checkout: one builtin skill + one .agents project skill. The .agents skill
    exists only to prove update does NOT touch it (issue #146)."""
    r = tmp_path / "repo"
    _write_skill(r / "meiva_builtins" / "skills", "builtin-a")
    _write_skill(r / ".agents" / "skills", "project-x")
    return r


def _update(repo: Path, home: Path, names: list[str] | None = None) -> int:
    return cmd_skill_update(names, repo=repo, binding=PROD_ELSEWHERE, home=home)


def test_update_lands_missing_and_reports(
    unit_home: Path, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _update(repo, unit_home) == 0
    out = capsys.readouterr().out
    assert "landed 'builtin-a'" in out
    assert "project-x" not in out
    assert (unit_home / "skills" / "builtin-a" / "SKILL.md").is_file()
    assert not (unit_home / "skills" / "project-x").exists()


def test_update_unknown_name_errors(
    unit_home: Path, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _update(repo, unit_home, ["project-x"]) == 0
    captured = capsys.readouterr()
    assert "'project-x' is not a built-in skill" in captured.err
    assert not (unit_home / "skills" / "project-x").exists()


def test_update_propagates_source_change(unit_home: Path, repo: Path) -> None:
    assert _update(repo, unit_home) == 0
    (repo / "meiva_builtins" / "skills" / "builtin-a" / "SKILL.md").write_text(
        "---\nname: builtin-a\ndescription: v2\n---\n\n# v2\n", encoding="utf-8"
    )
    assert _update(repo, unit_home) == 0
    assert "# v2" in (unit_home / "skills" / "builtin-a" / "SKILL.md").read_text(encoding="utf-8")


def test_update_of_an_unchanged_copy_reports_up_to_date(
    unit_home: Path, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _update(repo, unit_home) == 0
    capsys.readouterr()
    assert _update(repo, unit_home) == 0
    assert "'builtin-a' up to date" in capsys.readouterr().out


def test_update_replaces_a_local_edit_and_reports(
    unit_home: Path, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A local edit is converged to the source and the replacement is reported."""
    assert _update(repo, unit_home) == 0
    copy = unit_home / "skills" / "builtin-a" / "SKILL.md"
    copy.write_text("---\nname: builtin-a\ndescription: MINE\n---\n\nhands off\n", encoding="utf-8")
    capsys.readouterr()

    assert _update(repo, unit_home) == 0

    out = capsys.readouterr().out
    assert "local copy differed" in out
    body = copy.read_text(encoding="utf-8")
    assert "hands off" not in body and "description: d" in body


def test_update_keeps_preserved_subtrees(unit_home: Path, repo: Path) -> None:
    assert _update(repo, unit_home) == 0
    adapter = unit_home / "skills" / "builtin-a" / "people"
    adapter.mkdir()
    (adapter / "SKILL.md").write_text("---\nname: people\ndescription: l\n---\n", encoding="utf-8")
    (adapter / ".preserved").touch()
    (repo / "meiva_builtins" / "skills" / "builtin-a" / "SKILL.md").write_text(
        "---\nname: builtin-a\ndescription: v2\n---\n\n# v2\n", encoding="utf-8"
    )

    assert _update(repo, unit_home) == 0

    assert (adapter / "SKILL.md").is_file()
    assert "# v2" in (unit_home / "skills" / "builtin-a" / "SKILL.md").read_text(encoding="utf-8")


def test_update_refuses_worktree_repo_for_default_home(
    unit_home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`meiva skill update` from a worktree checkout must not write the prod home."""
    wt_repo = tmp_path / "repo" / ".worktrees" / "meiva-9999-task"
    _write_skill(wt_repo / "meiva_builtins" / "skills", "builtin-a")
    assert (
        cmd_skill_update(None, repo=wt_repo, binding=prod_home_is(unit_home), home=unit_home) == 1
    )
    assert "worktree" in capsys.readouterr().err
    assert not (unit_home / "skills" / "builtin-a").exists()
