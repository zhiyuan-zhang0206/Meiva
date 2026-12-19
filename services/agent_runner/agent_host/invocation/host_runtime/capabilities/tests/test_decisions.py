"""Pure decisions of the host capability service."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from base.agents.incarnation.host_capability_wire import CreateSchedule, MemoryHit
from meiva import schedules
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.decisions import (
    ScheduleSpec,
    schedule_spec,
    schedule_target,
    sdk_schedule_row,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.reads import (
    BORN_CHAIN_MAX_DEPTH,
    ancestor_path,
    memory_hits,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.schedule_rows import (
    schedule_wire,
)
from services.agent_runner.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from services.agent_runner.agent_host.invocation.host_schedules.store import ScheduleRow

_A = UUID("0190a000-0000-7000-8000-00000000000a")
_B = UUID("0190a000-0000-7000-8000-00000000000b")
_C = UUID("0190a000-0000-7000-8000-00000000000c")


def test_a_socket_request_becomes_a_spec_with_iso_run_at() -> None:
    request = CreateSchedule(
        name="remind",
        trigger_kind="at",
        message="Resume the task.",
        run_at=datetime(2026, 12, 18, 9, 0, tzinfo=UTC),
    )
    spec = schedule_spec(request)
    assert spec.run_at == "2026-12-18T09:00:00+00:00"
    assert spec.target is None and spec.timeout_seconds == 600


def test_the_target_defaults_to_the_creator() -> None:
    spec = ScheduleSpec(name="n", trigger_kind="every", message="m", interval_seconds=60)
    assert schedule_target(spec, _A) == str(_A)
    with pytest.raises(ValueError, match="target_agent is required"):
        _ = schedule_target(spec, None)
    named = ScheduleSpec(name="n", trigger_kind="every", message="m", target=7)
    assert schedule_target(named, None) == 7


def test_a_stored_row_reads_as_an_sdk_schedule_owned_by_its_creator() -> None:
    row = sdk_schedule_row(
        {"id": 3, "creator_alias": 406, "target_alias": 405, "delivery": {"delivered": True}}
    )
    assert row == {
        "id": 3,
        "creator_alias": 406,
        "target_alias": 405,
        # domain-owner-ok: key mirrors the public meiva.schedules.Schedule field.
        "owner_agent_id": 406,
        "created_by_agent_id": 406,
        "target_agent_id": 405,
    }
    with pytest.raises(TypeError, match="not a scalar"):
        _ = sdk_schedule_row({"id": 3, "tags": ["x"]})


def test_a_schedule_wire_row_round_trips_into_the_sdk_schedule() -> None:
    stamp = datetime(2026, 12, 17, tzinfo=UTC)
    row = ScheduleRow(
        id=7,
        name="nightly",
        description=None,
        trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=60),
        action="message",
        target_agent_uuid=str(_A),
        message="Check CI.",
        script_ref=None,
        script_text=None,
        created_by=f"agent:{_B}",
        timeout_seconds=600,
        enabled=True,
        next_fire_at=stamp,
        last_fired_at=None,
        last_error=None,
        created_at=stamp,
        updated_at=stamp,
    )
    wire = schedule_wire(row, owner=_B, node="mini", alias_for={_B: 406, _A: 405}.get)
    schedule = schedules.Schedule.model_validate(sdk_schedule_row(wire))
    assert schedule.id == 7
    # domain-owner-ok: reads the public meiva.schedules.Schedule field.
    assert (schedule.owner_agent_id, schedule.target_agent_id) == (406, 405)
    assert schedule.name == "nightly" and schedule.message == "Check CI."
    assert (schedule.trigger_kind, schedule.interval_seconds) == ("every", 60)


def test_memory_rows_become_hits_capped_at_k_and_malformed_rows_raise() -> None:
    rows: list[dict[str, object]] = [
        {"path": "a.md", "score": 0.9, "snippet": "alpha", "description": "A", "tags": ["t"]},
        {"path": "b.md", "score": 4.0, "snippet": "beta", "title": "B"},
        {"path": "c.md", "score": 0.1, "snippet": "gamma"},
    ]
    assert memory_hits(rows, k=2) == (
        MemoryHit(path="a.md", description="A", tags=("t",), score=0.9, chunk="alpha"),
        MemoryHit(path="b.md", description="", tags=(), score=4.0, chunk="beta"),
    )
    with pytest.raises(ValueError, match="malformed row"):
        _ = memory_hits([{"path": "a.md", "score": "high"}], k=1)


def test_the_ancestor_path_is_nearest_first_and_a_corrupt_chain_raises() -> None:
    assert ancestor_path(_C, {_C: _B, _B: _A, _A: None}) == (_B, _A)
    assert ancestor_path(_A, {}) == ()
    with pytest.raises(ValueError, match="returns to"):
        _ = ancestor_path(_C, {_C: _B, _B: _C})
    long_chain = {UUID(int=i): UUID(int=i + 1) for i in range(1, BORN_CHAIN_MAX_DEPTH + 3)}
    with pytest.raises(ValueError, match="exceeds"):
        _ = ancestor_path(UUID(int=1), long_chain)
