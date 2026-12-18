from __future__ import annotations

import stat
import subprocess
import sys
import time
from pathlib import Path

from base.native_process.umask.tests.unit_umask import under_unit_umask

_REPO = Path(__file__).resolve().parents[4]
_CREATES_FILE = Path(__file__).resolve().parents[2] / "umask" / "tests" / "child_creates_file.py"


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
                str(_CREATES_FILE),
                str(created),
            ],
            cwd=_REPO,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    assert done.stdout.strip().isdigit()
    deadline = time.monotonic() + 10
    while not created.exists():
        assert time.monotonic() < deadline, "the reparented program never created its file"
        time.sleep(0.02)
    assert stat.S_IMODE(created.stat().st_mode) == 0o644
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
