from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

from base.native_process.umask.masks import UNIT_UMASK

_CHILD = Path(__file__).with_name("child_fork_shell.py")


def test_a_terminal_shell_creates_files_with_the_usual_modes_under_a_unit_umask(
    tmp_path: Path,
) -> None:
    made = tmp_path / "made-by-the-shell"
    done = subprocess.run(  # noqa: S603 - fixed argv of this test's own child
        [sys.executable, str(_CHILD), str(made)],
        cwd=Path(__file__).resolve().parents[4],
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": ".", "MEIVA_HOME": os.environ["MEIVA_HOME"]},
        umask=UNIT_UMASK,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert stat.S_IMODE(made.stat().st_mode) == 0o644
