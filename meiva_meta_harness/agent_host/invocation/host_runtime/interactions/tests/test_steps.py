from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.conversation.user_delivery import StepItemIn
from meiva.support.host_sdk import SetSteps
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_host,
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER

_T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
_T1 = _T0 + timedelta(minutes=2)
_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_OTHER = UUID("0190a000-0000-7000-8000-000000000306")


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _writes(home: Path) -> HostLocalWrites:
    home.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _p, _a: True, _NoWake())
    (home / str(_AGENT)).mkdir(parents=True, exist_ok=True)
    writes.activate(_AGENT)
    record_local(writes.node.host_db, writes.node.local_node, _AGENT)
    return writes


def test_host_steps_read_write_and_clear(tmp_path: Path) -> None:
    now_box = [_T0]
    writes = _writes(tmp_path.resolve())
    steps = HostSteps(writes, lambda: now_box[0])
    empty = steps.read(_AGENT)
    assert empty.goal is None
    assert empty.steps == []
    assert empty.updated_at is None
    assert empty.max_visible_items == 6

    snap1 = steps.set(
        _AGENT,
        [
            StepItemIn(title="Inspect", status="in_progress"),
            StepItemIn(title="Verify", status="pending"),
        ],
        lambda _conn: None,
        goal="Inspect the change and verify it",
    )
    assert snap1.goal == "Inspect the change and verify it"
    assert snap1.updated_at == _T0
    assert [s.status_changed_at for s in snap1.steps] == [_T0, _T0]

    now_box[0] = _T1
    snap2 = steps.set(
        _AGENT,
        [
            StepItemIn(title="Inspect", status="done"),
            StepItemIn(title="Waiting for review before verification", status="in_progress"),
        ],
        lambda _conn: None,
        goal="Inspect the change and verify it",
    )
    assert snap2.goal == "Inspect the change and verify it"
    assert snap2.updated_at == _T1
    assert [s.status_changed_at for s in snap2.steps] == [_T1, _T1]
    assert steps.read(_AGENT) == snap2


def test_host_steps_clear_and_goal_validation(tmp_path: Path) -> None:
    now_box = [_T0]
    writes = _writes(tmp_path.resolve())
    steps = HostSteps(writes, lambda: now_box[0])
    _ = steps.set(
        _AGENT,
        [StepItemIn(title="Inspect", status="in_progress")],
        lambda _c: None,
        goal="Inspect the change",
    )
    cleared = steps.set(_AGENT, [], lambda _c: None)
    assert cleared.goal is None
    assert cleared.steps == []
    assert cleared.updated_at is None
    assert steps.read(_AGENT) == cleared
    with pytest.raises(ValueError, match="pass goal with the steps"):
        _ = steps.set(_AGENT, [StepItemIn(title="Work", status="in_progress")], lambda _c: None)
    for goal in ("", "   ", "No steps"):
        with pytest.raises(ValueError, match="clearing steps takes no goal"):
            _ = steps.set(_AGENT, [], lambda _c: None, goal=goal)


@pytest.mark.parametrize("goal", ["", "   ", "No steps"])
def test_set_steps_wire_clearing_rejects_any_supplied_goal(goal: str) -> None:
    with pytest.raises(ValidationError, match="clearing steps takes no goal"):
        _ = SetSteps(goal=goal, steps=[])
    assert SetSteps(goal=None, steps=[]).goal is None


def test_host_steps_rejects_an_agent_moved_to_another_host(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve())
    record_host(writes.node.host_db, _AGENT, "air", local_node=writes.node.local_node)
    steps = HostSteps(writes, lambda: _T0)
    with pytest.raises(NotCurrentHostError):
        _ = steps.set(
            _AGENT,
            [StepItemIn(title="Work", status="in_progress")],
            lambda _c: None,
            goal="Do the work",
        )
