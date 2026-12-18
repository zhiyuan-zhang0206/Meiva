from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from base.native_process.exec_domain import ExecProcessDomain
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.native_process.umask.masks import UNIT_UMASK
from base.native_process.umask.tests.unit_umask import under_unit_umask

_CREATES_FILE = Path(__file__).resolve().parents[1] / "umask" / "tests" / "child_creates_file.py"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_an_exec_child_of_a_unit_creates_files_the_user_could_before(tmp_path: Path) -> None:
    created = tmp_path / "agent-output.txt"
    own = tmp_path / "unit-own.db"
    with under_unit_umask():
        proc, _ = ExecProcessDomain.launch_posix(
            [sys.executable, str(_CREATES_FILE), str(created)],
            process_control=SYSTEM_PROCESS_CONTROL,
        )
        _ = proc.wait(timeout=30)
        with own.open("w"):
            pass
        assert os.umask(UNIT_UMASK) == UNIT_UMASK
    assert _mode(created) == 0o644
    assert _mode(own) == 0o600


def test_the_exec_launch_refuses_to_be_given_a_umask() -> None:
    with pytest.raises(ValueError, match="umask"):
        _ = ExecProcessDomain.launch_posix(
            [sys.executable, str(_CREATES_FILE)],
            process_control=SYSTEM_PROCESS_CONTROL,
            umask=0,
        )
