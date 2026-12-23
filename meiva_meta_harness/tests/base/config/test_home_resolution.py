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

from base import paths
from base.paths.home import home_from_env
from base.paths.tests.homes import point_home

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


def test_a_fresh_interpreter_with_no_variable_resolves_to_dot_meiva(tmp_path: Path) -> None:
    """Production depends on no variable: a process that never saw one lands on
    `~/.meiva`. Run in a child so nothing the test session pinned can leak in."""
    fake_home = tmp_path / "user"
    fake_home.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "MEIVA_HOME"}
    env["HOME"] = str(fake_home)
    result = subprocess.run(  # noqa: S603 — fixed argv, sys.executable owns the child
        [sys.executable, str(_CHILD), "meiva_home"],
        cwd=_REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(fake_home / ".meiva")
    assert (fake_home / ".meiva").is_dir()


def test_meiva_home_follows_the_variable_after_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Modules are imported; the variable changes afterwards, twice; each call
    answers for the home named at that moment."""
    first, second = tmp_path / "first", tmp_path / "second"
    point_home(monkeypatch, first)
    assert paths.meiva_home() == first
    point_home(monkeypatch, second)
    assert paths.meiva_home() == second
