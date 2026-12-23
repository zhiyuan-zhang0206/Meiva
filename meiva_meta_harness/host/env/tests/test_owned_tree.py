from __future__ import annotations

import signal
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from base.host.env.harness.owned_tree import (
    OwnedStop,
    OwnedTree,
    OwnedTreeSurvivedError,
    capture_owned_tree,
    running_process,
    stop_owned_tree,
)
from base.host.env.process_lifecycle import ProcessKind, StopPlan, stop_plan
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL

_PLAN = stop_plan(ProcessKind.EXTERNAL_CLI, harness="antigravity")
_CHILD = Path(__file__).with_name("_lifecycle_child.py")


def _stop(tree: OwnedTree, plan: StopPlan = _PLAN) -> OwnedStop:
    return stop_owned_tree(tree, plan=plan, process_control=SYSTEM_PROCESS_CONTROL)


@contextmanager
def _launch(
    scenario: str, *, own_session: bool
) -> Generator[tuple[subprocess.Popen[str], OwnedTree, OwnedProcess]]:
    # Launch the fixed test program with this environment's Python interpreter.
    leader = subprocess.Popen(  # noqa: S603
        [sys.executable, str(_CHILD), scenario],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=own_session,
    )
    child: OwnedProcess | None = None
    with leader:
        try:
            assert leader.stdout is not None
            child = OwnedProcess.capture(psutil.Process(int(leader.stdout.readline())))
            tree = capture_owned_tree(leader.pid, process_control=SYSTEM_PROCESS_CONTROL)
            assert tree is not None and tree.own_session is own_session
            yield leader, tree, child
        finally:
            leader.kill()
            if child is not None:
                _ = child.send_signal(signal.SIGKILL)


def test_a_session_is_stopped_after_its_leader_is_killed() -> None:
    with _launch("wait_child", own_session=True) as (leader, tree, child):
        leader.kill()
        assert leader.wait(timeout=3) != 0
        assert child.live()
        assert _stop(tree) is OwnedStop.STOPPED
        assert not child.live()
        assert _stop(tree) is OwnedStop.ABSENT
        assert capture_owned_tree(tree.pid, process_control=SYSTEM_PROCESS_CONTROL) is None


def test_a_child_in_its_own_session_is_stopped_with_a_parent_that_shares_our_group() -> None:
    with (
        _launch("wait_child", own_session=False) as (_, _, neighbour),
        _launch("wait_detached_child", own_session=False) as (leader, tree, child),
    ):
        assert SYSTEM_PROCESS_CONTROL.getsid(child.pid) == child.pid
        assert _stop(tree) is OwnedStop.STOPPED
        assert leader.wait(timeout=3) == -signal.SIGTERM
        assert not child.live()
        # A process of the same program and the same group that is not in the tree.
        assert neighbour.live()


@pytest.mark.parametrize("own_session", [True, False])
def test_a_process_with_another_birth_is_left_alone(own_session: bool) -> None:
    with _launch("wait_child", own_session=own_session) as (leader, tree, child):
        assert _stop(replace(tree, started_at=tree.started_at - 1)) is OwnedStop.FOREIGN
        assert leader.poll() is None
        assert child.live()


def test_a_process_that_takes_the_pid_while_the_session_is_listed_is_left_alone() -> None:
    """The leader is gone when the look begins, and its PID belongs to another process at the end."""
    with _launch("wait_child", own_session=True) as (leader, tree, child):
        looks: list[int] = []

        def running(pid: int) -> OwnedProcess | None:
            looks.append(pid)
            return None if len(looks) == 1 else running_process(pid)

        gone = replace(tree, started_at=tree.started_at - 1)
        stopped = stop_owned_tree(
            gone, plan=_PLAN, process_control=SYSTEM_PROCESS_CONTROL, running=running
        )
        assert stopped is OwnedStop.FOREIGN
        assert leader.poll() is None and child.live()


def test_a_child_that_does_not_stop_is_named() -> None:
    # Both signals are ones the child ignores.
    plan = replace(_PLAN, kill_signal=_PLAN.signal, grace_s=0.1, kill_wait_s=0.1)
    with _launch("wait_stubborn_child", own_session=False) as (_, tree, child):
        with pytest.raises(OwnedTreeSurvivedError) as raised:
            _ = _stop(tree, plan)
        assert raised.value.survivors == (child.pid,)
