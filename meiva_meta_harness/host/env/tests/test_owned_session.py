from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from base.clock import SYSTEM_TIMERS
from base.host.env.process_lifecycle import ProcessKind, stop_plan
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva_meta_harness.host.env.harness.owned_session import (
    capture_owned_session,
    stop_owned_session,
)

_PLAN = stop_plan(ProcessKind.EXTERNAL_CLI, harness="antigravity")
_CHILD = Path(__file__).with_name("_lifecycle_child.py")


def _launch(tmp_path: Path) -> subprocess.Popen[str]:
    # Launch the fixed test program with this environment's Python interpreter.
    return subprocess.Popen(  # noqa: S603
        [sys.executable, str(_CHILD), "wait_child"],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def test_own_session_reaps_a_real_child_after_its_leader_is_killed(tmp_path: Path) -> None:
    with _launch(tmp_path) as leader:
        owner = capture_owned_session(leader.pid, process_control=SYSTEM_PROCESS_CONTROL)
        assert leader.stdout is not None
        child = OwnedProcess.capture(psutil.Process(int(leader.stdout.readline())))
        try:
            leader.kill()
            assert leader.wait(timeout=3) != 0
            assert child.live()
        finally:
            stop_owned_session(
                owner,
                plan=_PLAN,
                timers=SYSTEM_TIMERS,
                process_control=SYSTEM_PROCESS_CONTROL,
            )
        assert not child.live()


def test_own_session_refuses_a_pid_with_a_different_birth(tmp_path: Path) -> None:
    with _launch(tmp_path) as leader:
        owner = capture_owned_session(leader.pid, process_control=SYSTEM_PROCESS_CONTROL)
        assert leader.stdout is not None and int(leader.stdout.readline()) > 1
        try:
            with pytest.raises(RuntimeError, match="identity changed"):
                stop_owned_session(
                    replace(owner, started_at=owner.started_at - 1),
                    plan=_PLAN,
                    timers=SYSTEM_TIMERS,
                    process_control=SYSTEM_PROCESS_CONTROL,
                )
            assert leader.poll() is None
        finally:
            stop_owned_session(
                owner,
                plan=_PLAN,
                timers=SYSTEM_TIMERS,
                process_control=SYSTEM_PROCESS_CONTROL,
            )
