from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

from base.native_process.umask.masks import (
    AGENT_CHILD_UMASK,
    AGENT_UMASK_LAUNCHER,
    AGENT_UMASK_TARGET_ENV,
    UNIT_UMASK,
    launcher_for,
)
from base.native_process.umask.tests.unit_umask import under_unit_umask

_CREATES_FILE = Path(__file__).with_name("child_creates_file.py")
_REPORTS_UMASK = Path(__file__).with_name("child_reports_umask.py")


def test_the_unit_umask_is_launchds_decimal_63() -> None:
    assert UNIT_UMASK == 63
    assert AGENT_CHILD_UMASK == 0o022


def test_a_sidecar_style_child_creates_owner_only_files(tmp_path: Path) -> None:
    created = tmp_path / "sidecar.db"
    _ = subprocess.run(  # noqa: S603 - fixed argv of this test's own child
        [sys.executable, str(_CREATES_FILE), str(created)],
        umask=UNIT_UMASK,
        check=True,
        timeout=30,
    )
    assert stat.S_IMODE(created.stat().st_mode) == 0o600


def test_the_launcher_starts_a_program_under_the_agent_umask_without_leaking_its_variable(
    tmp_path: Path,
) -> None:
    report = tmp_path / "report"
    cli_path, environ = launcher_for(sys.executable, {"PATH": os.environ["PATH"]})
    assert cli_path == str(AGENT_UMASK_LAUNCHER)
    with under_unit_umask():
        _ = subprocess.run(  # noqa: S603 - fixed argv of this test's own child
            [cli_path, str(_REPORTS_UMASK), str(report), AGENT_UMASK_TARGET_ENV],
            env=environ,
            check=True,
            timeout=30,
        )
    assert report.read_text() == f"{AGENT_CHILD_UMASK:o} False"


def test_the_launcher_names_its_missing_target() -> None:
    done = subprocess.run(  # noqa: S603 - fixed argv of this test's own child
        [str(AGENT_UMASK_LAUNCHER), "-v"],
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert done.returncode != 0
    assert AGENT_UMASK_TARGET_ENV in done.stderr
