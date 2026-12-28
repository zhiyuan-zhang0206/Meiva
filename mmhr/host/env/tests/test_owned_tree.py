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

from base.host.boundary.untyped import object_of
from base.host.env.harness.owned_tree import (
    OwnedStop,
    OwnedTree,
    OwnedTreeStop,
    OwnedTreeSurvivedError,
    capture_owned_tree,
    stop_owned_tree,
)
from base.host.env.process_lifecycle import ProcessKind, StopPlan, stop_plan
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.native_process.tests.fake_process_control import FakeProcessControl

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
            child_pid = object_of(leader.stdout.readline)
            assert isinstance(child_pid, str)
            child = OwnedProcess.capture(psutil.Process(int(child_pid)))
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


def _failed_stop(tree: OwnedTree, sessions: dict[int, int]) -> OwnedTreeStop:
    """A stop whose first attempt could not list the session."""
    control = FakeProcessControl(sessions=sessions, forward_to=SYSTEM_PROCESS_CONTROL)
    stop = OwnedTreeStop(tree, control)
    control.session_error = RuntimeError("the process table could not be read")
    with pytest.raises(RuntimeError, match="could not be read"):
        _ = stop.attempt(plan=_PLAN)
    control.session_error = None
    return stop


def test_a_retry_leaves_a_session_that_took_over_the_number() -> None:
    """The recorded session is gone. A new process got its number, started a child and ended, so
    nothing but the number of the child's session is left to see."""
    with _launch("wait_child", own_session=True) as (leader, tree, child):
        leader.kill()
        _ = leader.wait(timeout=3)
        stop = _failed_stop(replace(tree, started_at=tree.started_at - 1), {})
        assert stop.attempt(plan=_PLAN) is OwnedStop.ABSENT
        assert child.live()


def test_a_retry_finds_the_rest_of_a_session_that_a_known_member_is_still_in() -> None:
    with (
        _launch("wait_child", own_session=True) as (leader, tree, child),
        _launch("wait_child", own_session=True) as (joined, _, _),
    ):
        # Not a child of the leader: only the number of its session shows that it belongs here.
        stop = _failed_stop(tree, {joined.pid: tree.pid})
        assert stop.attempt(plan=_PLAN) is OwnedStop.STOPPED
        assert leader.wait(timeout=3) and joined.wait(timeout=3)
        assert not child.live()


def test_a_child_that_does_not_stop_is_named() -> None:
    # Both signals are ones the child ignores.
    plan = replace(_PLAN, kill_signal=_PLAN.signal, grace_s=0.1, kill_wait_s=0.1)
    with _launch("wait_stubborn_child", own_session=False) as (_, tree, child):
        with pytest.raises(OwnedTreeSurvivedError) as raised:
            _ = _stop(tree, plan)
        assert raised.value.survivors == (child.pid,)
