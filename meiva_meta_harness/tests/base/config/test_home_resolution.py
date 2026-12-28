"""The home is `$MEIVA_HOME` when set, else `~/.meiva`, read every time it is asked.

`base.paths.home.resolve_meiva_home` is the one resolver; `base.paths.meiva_home()`
is the in-process door built on it. Nothing captures the home at import, there is no
pointer file and no in-process injection channel: a process that changes the variable
is followed by every later call.

The default-home cases point HOME at a temporary directory, so a bug here can never
read, create or write the user's real `~/.meiva`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from base.paths.home import home_from_env

_REPO = Path(__file__).resolve().parents[4]
_CHILD = Path(__file__).with_name("_home_child.py")


# meiva:note
# `home_from_env` is the pure resolver; `resolve_meiva_home` is its ambient binding for a
# meiva:note
# composition root. The pure cases hand it a dict and a user home, so a bug here can never
# meiva:note
# read, create or write the user's real `~/.meiva`.


@pytest.fixture
def user_home(tmp_path: Path) -> Path:
    home = tmp_path / "user"
    home.mkdir()
    return home


def test_unset_resolves_to_dot_meiva_under_home(user_home: Path) -> None:
    assert home_from_env({}, user_home=user_home) == user_home / ".meiva"


def test_empty_counts_as_unset(user_home: Path) -> None:
    assert home_from_env({"MEIVA_HOME": ""}, user_home=user_home) == user_home / ".meiva"


def test_explicit_value_is_used_verbatim(tmp_path: Path, user_home: Path) -> None:
    env = {"MEIVA_HOME": str(tmp_path / ".meiva-gateway")}
    assert home_from_env(env, user_home=user_home) == tmp_path / ".meiva-gateway"


def test_tilde_expands_against_the_given_user_home(user_home: Path) -> None:
    env = {"MEIVA_HOME": "~/.meiva-x"}
    assert home_from_env(env, user_home=user_home) == user_home / ".meiva-x"


@pytest.mark.parametrize("raw", ["relative/home", "~other/.meiva"])
def test_a_relative_home_is_refused(user_home: Path, raw: str) -> None:
    """A relative home would follow the working directory."""
    with pytest.raises(ValueError, match="absolute"):
        home_from_env({"MEIVA_HOME": raw}, user_home=user_home)


# meiva:note
# What the ambient bindings answer in a fresh interpreter whose environment names `home` (none when
# `None`) and `user_home`: nothing the test session pinned reaches it.
def _ambient(scenario: str, *args: Path, home: Path | None, user_home: Path) -> list[Path]:
    env = {key: value for key, value in os.environ.items() if key != "MEIVA_HOME"}
    env["HOME"] = str(user_home)
    if home is not None:
        env["MEIVA_HOME"] = str(home)
    result = subprocess.run(  # noqa: S603 — fixed argv, sys.executable owns the child
        [sys.executable, str(_CHILD), scenario, *map(str, args)],
        cwd=_REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [Path(line) for line in result.stdout.splitlines()]


def test_a_fresh_interpreter_with_no_variable_resolves_to_dot_meiva(user_home: Path) -> None:
    """Production depends on no variable: a process that never saw one lands on `~/.meiva`."""
    assert _ambient("meiva_home", home=None, user_home=user_home) == [user_home / ".meiva"]
    assert (user_home / ".meiva").is_dir()


def test_meiva_home_repairs_owner_only_mode(tmp_path: Path, user_home: Path) -> None:
    """The unit root cannot retain permissions inherited from a lax umask."""
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o755)

    assert _ambient("meiva_home", home=home, user_home=user_home) == [home]
    assert home.stat().st_mode & 0o777 == 0o700


def test_meiva_home_follows_the_variable_after_import(tmp_path: Path, user_home: Path) -> None:
    """Modules are imported; the variable changes afterwards; each call answers for the home
    named at that moment."""
    first, second = tmp_path / "first", tmp_path / "second"
    assert _ambient("follow", second, home=first, user_home=user_home) == [first, second]


# meiva:note
# The home handed in is created owner-only like `meiva_home()` creates the ambient one, the helpers
# that create their directory still do, and the ambient home is
# not read: its mode stays what the test set, where `meiva_home()` would have repaired it to 0700.
def test_an_explicit_home_is_created_owner_only_and_the_ambient_home_is_not_read(
    tmp_path: Path, user_home: Path
) -> None:
    ambient, other = tmp_path / "ambient", tmp_path / "elsewhere" / "home"
    ambient.mkdir()
    ambient.chmod(0o755)
    other.parent.mkdir()

    assert _ambient("logs_dir", other, home=ambient, user_home=user_home) == [other / "logs"]

    assert other.stat().st_mode & 0o777 == 0o700
    assert (other / "logs").is_dir()
    assert ambient.stat().st_mode & 0o777 == 0o755
    assert list(ambient.iterdir()) == []
