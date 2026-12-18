from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import base
from base.native_process.umask.masks import (
    AGENT_CHILD_UMASK,
    AGENT_UMASK_LAUNCHER,
    AGENT_UMASK_TARGET_ENV,
    UNIT_UMASK,
    launcher_for,
)
from base.native_process.umask.tests.unit_umask import under_unit_umask

_CREATE = "import sys; open(sys.argv[1], 'w').close()"
_REPO = Path(base.__file__).resolve().parents[1]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + 10
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} was never created"
        time.sleep(0.02)


def test_the_unit_umask_is_launchds_decimal_63() -> None:
    assert UNIT_UMASK == 63
    assert AGENT_CHILD_UMASK == 0o022


def test_a_sidecar_style_child_creates_owner_only_files(tmp_path: Path) -> None:
    created = tmp_path / "sidecar.db"
    _ = subprocess.run(  # noqa: S603 - fixed argv of this test's own child
        [sys.executable, "-c", _CREATE, str(created)], umask=UNIT_UMASK, check=True, timeout=30
    )
    assert _mode(created) == 0o600


def test_the_launcher_starts_a_program_under_the_agent_umask_without_leaking_its_variable(
    tmp_path: Path,
) -> None:
    report = tmp_path / "report"
    program = (
        "import os, sys\n"
        "mask = os.umask(0)\n"
        f"left = {AGENT_UMASK_TARGET_ENV!r} in os.environ\n"
        "open(sys.argv[1], 'w').write(f'{mask:o} {left}')\n"
    )
    cli_path, environ = launcher_for(sys.executable, {"PATH": os.environ["PATH"]})
    assert cli_path == str(AGENT_UMASK_LAUNCHER)
    with under_unit_umask():
        _ = subprocess.run(  # noqa: S603 - fixed argv of this test's own child
            [cli_path, "-c", program, str(report)], env=environ, check=True, timeout=30
        )
    assert report.read_text() == f"{AGENT_CHILD_UMASK:o} False"


def test_the_launcher_names_its_missing_target(tmp_path: Path) -> None:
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


def test_a_reparented_program_resets_the_mask_but_its_logs_stay_owner_only(tmp_path: Path) -> None:
    log = tmp_path / "session.log"
    created = tmp_path / "shell-output.txt"
    with under_unit_umask():
        done = subprocess.run(  # noqa: S603 - fixed argv of this test's own child
            [
                sys.executable,
                "-m",
                "base.native_process.reparent",
                str(log),
                str(log),
                sys.executable,
                "-c",
                _CREATE,
                str(created),
            ],
            cwd=_REPO,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    assert done.stdout.strip().isdigit()
    _wait_for(created)
    assert _mode(created) == 0o644
    assert _mode(log) == 0o600
