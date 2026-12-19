from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.agents.inbox.host_write import NotCurrentHostError
from base.agents.incarnation.host_sdk import SetSteps
from base.api_contracts.user_delivery import AgentStepsSnapshot, StepItemIn
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    OPERATOR,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_local
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import (
    HostSteps,
    apply_operator_steps,
)

_T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
_T1 = _T0 + timedelta(minutes=2)
_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_OTHER = UUID("0190a000-0000-7000-8000-000000000306")


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _writes(home: Path) -> HostLocalWrites:
    home.mkdir(parents=True, exist_ok=True)
    membership = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS[OPERATOR]), verify_document(membership).revision.digest
    )
    node = HostLocalNode(home, home / "host.db", log, "mini", False, 2, Lock())
    writes = HostLocalWrites(node, lambda _p, _a: True, _NoWake())
    writes.append_membership(membership)
    (home / str(_AGENT)).mkdir(parents=True, exist_ok=True)
    origin = signed_link(
        index=0, host="mini", kind=LinkKind.ORIGIN, previous=None, signer=OPERATOR, agent=_AGENT
    )
    writes.activate(_AGENT, (origin,))
    record_local(writes.node.host_db, writes.node.local_node, _AGENT)
    return writes


def test_host_steps_read_write_and_apply_operator_steps(tmp_path: Path) -> None:
    now_box = [_T0]
    writes = _writes(tmp_path.resolve())
    steps = HostSteps(writes, lambda: now_box[0])
    body = json.dumps({"agent": str(_AGENT)}).encode()

    status, raw, _ = apply_operator_steps(
        steps, lambda a: a, agent=_AGENT, body=body, authorize=lambda _t, _s: None
    )
    assert status == 200
    empty = AgentStepsSnapshot.model_validate_json(raw)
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

    status2, raw2, _ = apply_operator_steps(
        steps, lambda a: a, agent=_AGENT, body=body, authorize=lambda _t, _s: None
    )
    assert status2 == 200
    loaded = AgentStepsSnapshot.model_validate_json(raw2)
    assert loaded == snap2


def test_host_steps_clear_and_goal_validation(tmp_path: Path) -> None:
    now_box = [_T0]
    writes = _writes(tmp_path.resolve())
    steps = HostSteps(writes, lambda: now_box[0])
    body = json.dumps({"agent": str(_AGENT)}).encode()
    _ = steps.set(
        _AGENT,
        [StepItemIn(title="Inspect", status="in_progress")],
        lambda _conn: None,
        goal="Inspect the change",
    )

    cleared = steps.set(_AGENT, [], lambda _conn: None)
    assert cleared.goal is None
    assert cleared.steps == []
    assert cleared.updated_at is None
    status3, raw3, _ = apply_operator_steps(
        steps, lambda a: a, agent=_AGENT, body=body, authorize=lambda _t, _s: None
    )
    assert status3 == 200
    assert AgentStepsSnapshot.model_validate_json(raw3).goal is None

    with pytest.raises(ValueError, match="pass goal with the steps"):
        _ = steps.set(
            _AGENT,
            [StepItemIn(title="Work", status="in_progress")],
            lambda _conn: None,
        )
    for goal in ("", "   ", "No steps"):
        with pytest.raises(ValueError, match="clearing steps takes no goal"):
            _ = steps.set(_AGENT, [], lambda _conn: None, goal=goal)


@pytest.mark.parametrize("goal", ["", "   ", "No steps"])
def test_set_steps_wire_clearing_rejects_any_supplied_goal(goal: str) -> None:
    with pytest.raises(ValidationError, match="clearing steps takes no goal"):
        _ = SetSteps(goal=goal, steps=[])
    assert SetSteps(goal=None, steps=[]).goal is None


def test_host_steps_operator_errors(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve())
    steps = HostSteps(writes, lambda: _T0)
    body = json.dumps({"agent": str(_AGENT)}).encode()
    with pytest.raises(ValueError, match="different Agent"):
        _ = apply_operator_steps(
            steps,
            lambda a: a,
            agent=_AGENT,
            body=json.dumps({"agent": str(_OTHER)}).encode(),
            authorize=lambda _t, _s: None,
        )

    status_missing, _, _ = apply_operator_steps(
        None, lambda a: a, agent=_AGENT, body=body, authorize=lambda _t, _s: None
    )
    assert status_missing == 404


def test_host_steps_rejects_frozen_agent(tmp_path: Path) -> None:
    writes = _writes(tmp_path.resolve())
    writes.freeze_for_transfer(_AGENT)
    steps = HostSteps(writes, lambda: _T0)
    with pytest.raises(NotCurrentHostError):
        _ = steps.set(
            _AGENT,
            [StepItemIn(title="Work", status="in_progress")],
            lambda _c: None,
            goal="Do the work",
        )
