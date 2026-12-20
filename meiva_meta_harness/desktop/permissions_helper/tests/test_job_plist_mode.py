# meiva:note
# The installed job definition's mode belongs to the installation, not to the shell that ran it.
#
from __future__ import annotations

import os
import plistlib
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from meiva_meta_harness.desktop.permissions_helper import launchd_job as jobs
from meiva_meta_harness.host.system.cron.mechanics import LAUNCHD_PLIST_MODE, write_launchd_plist


# meiva:note
# Run one write under a chosen umask and restore the process-wide value afterwards.
@contextmanager
def _umask(value: int) -> Generator[None]:
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


def _body(home: Path, *, executable: str = "/private/test/MeivaPermissionsHelper") -> bytes:
    return plistlib.dumps(
        {
            "Label": jobs.helper_job_label(home),
            "KeepAlive": {"SuccessfulExit": False},
            "ProgramArguments": [executable],
            "EnvironmentVariables": {
                "MEIVA_PERMISSIONS_HELPER_SOCKET": str(home / "run/permissions-helper.9223.sock"),
            },
        }
    )


@pytest.mark.parametrize("umask", [0o022, 0o002, 0o077])
def test_the_written_definition_carries_the_installation_mode_whatever_the_umask(
    tmp_path: Path, umask: int
) -> None:
    path = tmp_path / f"job-{umask:o}.plist"

    with _umask(umask):
        write_launchd_plist(path, b"<plist/>")

    assert stat.S_IMODE(path.stat().st_mode) == LAUNCHD_PLIST_MODE
    assert LAUNCHD_PLIST_MODE & 0o022 == 0


# meiva:note
# An installation that predates the explicit mode left 0664 behind. Installation repairs the mode of a
# definition this user owns and reads it; it never touches contents, and it leaves a definition it
# does not own alone.
def test_a_definition_installed_before_the_explicit_mode_is_repaired(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    path = home / "job.plist"
    write_launchd_plist(path, _body(home))
    path.chmod(0o664)

    repair = jobs.repair_job_plist_mode(path, uid=os.getuid())

    assert repair is not None and "0664" in repair and "0644" in repair
    assert stat.S_IMODE(path.stat().st_mode) == LAUNCHD_PLIST_MODE
    assert path.read_bytes() == _body(home)


def test_the_repair_never_touches_a_definition_this_user_does_not_own(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    path = home / "job.plist"
    write_launchd_plist(path, _body(home))
    path.chmod(0o664)

    assert jobs.repair_job_plist_mode(path, uid=os.getuid() + 1) is None
    assert stat.S_IMODE(path.stat().st_mode) == 0o664


# meiva:note
# A symlink is not a definition this repair rewrites: it is left untouched.
def test_a_definition_that_is_not_ours_to_repair_is_left_for_the_check(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    real = home / "real.plist"
    write_launchd_plist(real, _body(home))
    real.chmod(0o664)
    link = home / "job.plist"
    link.symlink_to(real)

    assert jobs.repair_job_plist_mode(link, uid=os.getuid()) is None
    assert stat.S_IMODE(real.stat().st_mode) == 0o664
