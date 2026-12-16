from __future__ import annotations

from pathlib import Path

from base.paths.home import home_checkout_error


def _home_with_source(tmp_path: Path) -> Path:
    home = tmp_path / ".meiva"
    (home / "source").mkdir(parents=True)
    return home


def test_a_home_without_source_accepts_any_checkout(tmp_path: Path) -> None:
    assert home_checkout_error(tmp_path / "some-worktree", home=tmp_path) is None


def test_the_homes_own_source_is_accepted(tmp_path: Path) -> None:
    home = _home_with_source(tmp_path)
    assert home_checkout_error(home / "source", home=home) is None


def test_another_checkout_is_refused_with_both_paths_and_the_way_out(tmp_path: Path) -> None:
    home = _home_with_source(tmp_path)
    error = home_checkout_error(tmp_path / "worktrees" / "dev", home=home)
    assert error is not None
    assert str(tmp_path / "worktrees" / "dev") in error
    assert str(home) in error
    assert str(home / "source" / ".venv" / "bin" / "meiva") in error
    assert "set MEIVA_HOME" in error


def test_a_symlinked_spelling_of_the_same_checkout_is_the_same_checkout(tmp_path: Path) -> None:
    home = _home_with_source(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(home / "source")
    assert home_checkout_error(alias, home=home) is None
