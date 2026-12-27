"""base/paths/__init__.py unit tests — MEIVA_HOME resolution + path helpers + first-access mkdir."""

from functools import partial
from pathlib import Path

import pytest

from base import paths
from base.paths.home import is_default_home_of, is_prod_install, user_home


def test_meiva_home_repairs_owner_only_mode(unit_home: Path):
    """The unit root cannot retain permissions inherited from a lax umask."""
    unit_home.chmod(0o755)

    assert paths.meiva_home() == unit_home
    assert unit_home.stat().st_mode & 0o777 == 0o700


def test_is_default_home_of_compares_against_the_given_account_not_the_process(tmp_path: Path):
    account = tmp_path / "account"
    assert is_default_home_of(account / ".meiva", user_home=account)
    assert is_default_home_of(account / "elsewhere" / ".." / ".meiva", user_home=account)
    assert not is_default_home_of(account / ".meiva-foo", user_home=account)
    assert not is_default_home_of(user_home() / ".meiva", user_home=account)


def test_is_default_home_of_follows_a_symlinked_spelling_of_the_same_directory(tmp_path: Path):
    account = tmp_path / "account"
    (account / ".meiva").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(account / ".meiva")

    assert is_default_home_of(alias, user_home=account)


def test_is_prod_install_needs_the_default_home_and_a_non_worktree_checkout(tmp_path: Path):
    account = tmp_path / "account"
    installed = partial(is_prod_install, user_home=account)
    home = account / ".meiva"
    assert installed(repo=home / "host" / "releases" / "rel-1", home=home)
    assert not installed(repo=tmp_path / "Meiva" / ".worktrees" / "x", home=home)
    assert not installed(repo=tmp_path / ".claude" / "worktrees" / "x", home=home)
    assert not installed(repo=home / "host" / "releases" / "rel-1", home=tmp_path / "scratch-home")


# meiva:note
# The home handed in is created owner-only like `meiva_home()` creates the ambient one, the helpers
# that create their directory still do, and the ambient home is
# not read: its mode stays what the test set, where `meiva_home()` would have repaired it to 0700.
def test_an_explicit_home_is_created_owner_only_and_the_ambient_home_is_not_read(
    unit_home: Path, tmp_path_factory: pytest.TempPathFactory
):
    other = tmp_path_factory.mktemp("elsewhere") / "home"
    unit_home.chmod(0o755)

    paths.logs_dir(home=other)

    assert other.stat().st_mode & 0o777 == 0o700
    assert (other / "logs").is_dir()
    assert unit_home.stat().st_mode & 0o777 == 0o755
    assert list(unit_home.iterdir()) == []


def test_a_relative_home_is_refused_before_anything_is_created(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.chdir(tmp_path)
    refused = Path("never-created-relative-home-for-test")

    with pytest.raises(ValueError, match="absolute"):
        paths.logs_dir(home=refused)

    assert list(tmp_path.iterdir()) == []


def test_permissions_helper_app_path_is_pure_and_dir_ensures_owner_only_home(
    tmp_path: Path,
) -> None:
    missing_home = tmp_path / "uncreated-home"

    assert paths.permissions_helper_app_path(missing_home) == missing_home / "helper"
    assert not missing_home.exists()

    ensured = paths.permissions_helper_app_dir(home=missing_home)
    assert ensured == missing_home / "helper"
    assert missing_home.stat().st_mode & 0o777 == 0o700
    assert not ensured.exists()
