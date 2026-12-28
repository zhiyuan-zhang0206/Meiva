# meiva:note
# A foreground command as a real process group: what ends it and what it leaves behind.
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil

from base.host.boundary.untyped import object_of
from base.paths.tests.fake_scratch import FakeScratch
from meiva.shell import command_plan, follow
from meiva.shell.foreground import ForegroundCommand

_ENV = {"PATH": os.defpath}


def _start(cmd: str, tmp_path: Path) -> ForegroundCommand:
    return ForegroundCommand.start(cmd, cwd=str(tmp_path), env=_ENV, scratch=FakeScratch(tmp_path))


# meiva:note
# Whether the group is gone. macOS answers EPERM for a group whose last members have exited and
# wait to be reaped: nothing in it runs, but it is not gone yet, so the poll goes on.
def _group_ends(pgid: int, *, seconds: float = 10.0) -> bool:
    for _ in range(int(seconds / 0.05)):
        try:
            with contextlib.suppress(PermissionError):
                os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _scratch(tmp_path: Path) -> Path:
    return tmp_path / f"{command_plan.SCRATCH_PREFIX}1"


def test_a_finished_command_leaves_no_process_and_no_directory(tmp_path: Path) -> None:
    command = _start("echo out; echo err >&2; exit 5", tmp_path)
    assert command.wait(20) == 5
    assert command.output() == ("out\n", "err\n")
    command.finish()
    assert _group_ends(command.pid)
    assert not _scratch(tmp_path).exists()


def test_a_process_the_command_leaves_running_outlives_the_call(tmp_path: Path) -> None:
    command = _start("sleep 300 & echo $!", tmp_path)
    assert command.wait(20) == 0
    left = int(command.output()[0])
    command.finish()
    assert psutil.pid_exists(left)
    os.killpg(command.pid, signal.SIGKILL)


def test_stopping_reaches_a_group_that_ignores_the_first_signal(tmp_path: Path) -> None:
    command = _start("trap '' TERM; echo ready; while :; do sleep 0.1; done", tmp_path)
    assert command.wait(0.5) is None
    command.stop()
    assert _group_ends(command.pid)
    assert not _scratch(tmp_path).exists()


# meiva:note
# The execution child is killed without a chance to clean up: SIGKILL to its own process group,
# which the command is not in.
def test_killing_the_caller_stops_the_command(tmp_path: Path) -> None:
    caller = subprocess.Popen(  # noqa: S603 - fixed interpreter and fixed program
        [sys.executable, str(Path(__file__).with_name("foreground_probe.py")), str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env={
            **_ENV,
            "PYTHONPATH": str(Path(__file__).parents[3]),
            "MEIVA_HOME": str(tmp_path / "home"),
        },
    )
    assert caller.stdout is not None
    pgid = int(str(object_of(caller.stdout.readline)))
    os.killpg(pgid, 0)
    os.killpg(caller.pid, signal.SIGKILL)
    _ = caller.wait(timeout=10)
    caller.stdout.close()
    assert _group_ends(pgid)
    assert not _scratch(tmp_path).exists()


def test_the_follower_repeats_all_output_and_the_exit_code(tmp_path: Path) -> None:
    command = _start("echo one; echo two >&2; sleep 0.5; echo three; exit 9", tmp_path)
    followed = subprocess.run(  # noqa: S603 - fixed interpreter and this package's own file
        [sys.executable, "-I", "-S", follow.__file__, str(_scratch(tmp_path)), str(command.pid)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert followed.returncode == 9
    assert sorted(followed.stdout.split()) == ["one", "three", "two"]
    assert command.wait(10) == 9
    command.finish()


def test_the_follower_reports_a_command_killed_without_a_code(tmp_path: Path) -> None:
    command = _start("sleep 300", tmp_path)
    os.killpg(command.pid, signal.SIGKILL)
    assert command.wait(10) == -signal.SIGKILL
    assert follow.follow(_scratch(tmp_path), command.pid) == 137
    command.finish()
