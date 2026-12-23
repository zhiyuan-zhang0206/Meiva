# meiva:note
# `expand_home`: a leading tilde is the home the caller read, and nothing else is guessed.

from __future__ import annotations

from pathlib import Path

import pytest

from base.paths.expand import expand_home

_HOME = Path("/home/the-agent")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("~", _HOME),
        ("~/out/result.png", _HOME / "out/result.png"),
        ("~///etc/passwd", _HOME / "etc/passwd"),
        ("/abs/result.png", Path("/abs/result.png")),
    ],
)
def test_a_leading_tilde_expands_against_the_home_the_caller_read(
    path: str, expected: Path
) -> None:
    assert expand_home(path, user_home=_HOME) == expected


def test_another_users_home_is_refused_rather_than_resolved() -> None:
    with pytest.raises(ValueError, match="names another user's home"):
        expand_home("~someone/result.png", user_home=_HOME)
