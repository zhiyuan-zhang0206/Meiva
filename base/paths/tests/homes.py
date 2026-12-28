"""Directories a test uses as a Meiva home or as an OS user's home, passed on as values."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from base.paths.scratch import SYSTEM_SCRATCH


@pytest.fixture
def unit_home(tmp_path: Path) -> Path:
    """A fresh per-test directory to hand to the code under test as its Meiva home. The process's
    own home stays the suite's: code that still resolves it there does not see this directory.

    The directory is BARE — no `machine_name`, no `role`, no `.env`. That is
    not an oversight to fix: this fixture legitimately models two different
    homes, and an empty dir is the only state both of them start from.

    * A **virgin home** — never installed, never through `meiva start`. Tests here
      assert the ABSENCE of the identity files, e.g.
      `test_start_arg_writes_to_file_for_persistence`, whose premise is "all env
      empty, files also do not exist".
    * An **installed unit** — a home some earlier step gave an identity. The CLI
      tests that run `meiva skill install` need this one: a local-path install
      records `local:<machine>` provenance in the cluster registry, and
      its explicit machine owner rejects a missing name.

    **Do not pre-write an identity here to make the second kind pass.** It looks
    free — the installed-unit tests go green and nothing else obviously cares —
    but it silently converts every `unit_home` in the repo to the installed
    meaning. The only tests that can object are the few whose whole premise is
    the absence, and they object only if their premise was written down; the
    rest stay green while quietly testing a different world.

    The opt-in for the installed meaning is `installed_machine_identity` in
    `meiva_meta_harness/cli/database/tests/cli_tests.py` — a module takes it with one line:
    `pytestmark = pytest.mark.usefixtures("installed_machine_identity")`.
    """
    return tmp_path


# meiva:note
# `unit_home` at a short path under `/tmp`, removed after the test.
#
# Registered under the name `unit_home`: a module whose tests start or fake a pty-sessions
# service imports it (`short_unit_home as short_unit_home`) in place of `unit_home`, and its
# tests keep taking `unit_home`. Under pytest's
# `tmp_path` (a long TMPDIR or user name) `<home>/run/pty-sessions.sock` passes the
# sun_path bound and the service binds in the user's shared `/tmp/meiva-pty-<uid>`
# fallback, the directory the user's live services also use; under this home every
# socket stays inside the test's own directory.
@pytest.fixture(name="unit_home")
def short_unit_home() -> Iterator[Path]:
    with SYSTEM_SCRATCH.make(prefix="meiva-home-", parent=Path("/tmp")) as home:  # noqa: S108
        yield home.resolve()


@pytest.fixture
def default_home(tmp_path: Path) -> Path:
    """The home directory of a fake OS user, whose `~/.meiva` is the default Meiva home.

    A test of what follows `$HOME` runs a child process with it in the child's environment."""
    user_home = tmp_path / "user"
    user_home.mkdir()
    return user_home
