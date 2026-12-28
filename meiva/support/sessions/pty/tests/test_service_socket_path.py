"""The socket path of a home always fits `sun_path`, which counts bytes and not characters."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from base.paths.tests.homes import short_unit_home as short_unit_home
from meiva.support.sessions.pty.paths import SUN_PATH_MAX, fallback_dir, service_socket_path

# One, two, three and four bytes in UTF-8, and a byte that is not UTF-8 at all.
_LETTERS = ["h", "\u00e9", "\u5bb6", "\U0001f3e0", "\udcff"]


@pytest.mark.parametrize("letter", _LETTERS, ids=["ascii", "latin", "cjk", "emoji", "undecodable"])
def test_a_home_of_any_length_gets_a_path_that_fits(letter: str) -> None:
    for length in range(1, SUN_PATH_MAX + 10):
        run = Path("/", letter * length, "run")
        natural = run / "pty-sessions.sock"
        path = service_socket_path(run)
        fits = len(os.fsencode(natural)) <= SUN_PATH_MAX
        assert path == natural if fits else path.parent == fallback_dir()
        assert len(os.fsencode(path)) <= SUN_PATH_MAX


def test_the_longest_path_kept_in_a_home_can_be_bound(unit_home: Path) -> None:
    """The service binds the path under the suffix `.new` first and then renames it."""
    room = SUN_PATH_MAX - len(os.fsencode(unit_home / "run" / "pty-sessions.sock")) - 1
    run = unit_home / ("\u5bb6" * (room // 3) + "h" * (room % 3)) / "run"
    run.mkdir(parents=True)
    path = service_socket_path(run)
    assert path.parent == run
    assert len(os.fsencode(path)) == SUN_PATH_MAX
    for name in (path, path.with_suffix(".new")):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(name))


def test_the_fallback_name_of_a_home_never_changes() -> None:
    """A running service and a client of another release must compute the same name."""
    path = service_socket_path(Path("/", "h" * 100, "run"))
    assert path == fallback_dir() / "ab0dfa2ce3cf.sock"
