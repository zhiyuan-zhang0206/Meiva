"""Pure decisions of the host capability service."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest

from base.api_contracts.host.host_capability_wire import CreateSchedule, MemoryHit
from meiva import schedules
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.decisions import (
    ScheduleSpec,
    schedule_spec,
    schedule_target,
    sdk_schedule_row,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.reads import (
    BORN_CHAIN_MAX_DEPTH,
    ancestor_path,
    memory_hits,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_rows import (
    schedule_wire,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.contracts import entry_of
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import ScheduleRow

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
    wire = schedule_wire(row, owner=_B, node="mini", alias_for={_B: 306, _A: 305}.get)
    schedule = schedules.Schedule.model_validate_json(sdk_schedule_row(wire).model_dump_json())
    with pytest.raises(ValueError, match="Extra inputs"):
        _ = sdk_schedule_row({**wire, "unexpected": 1})
    with pytest.raises(ValueError, match="Extra inputs"):
        _ = schedules.Schedule.model_validate({**schedule.model_dump(), "unexpected": 1})
    assert schedule.next_launch_at == stamp
    assert schedule.id == 7
    assert (schedule.created_by_agent_uuid, schedule.created_by_alias) == (str(_B), 306)
    assert (schedule.target_agent_uuid, schedule.target_alias) == (str(_A), 305)
    unnamed = sdk_schedule_row(schedule_wire(row, owner=_B, node="mini", alias_for={_A: 305}.get))
    assert (unnamed.created_by_agent_uuid, unnamed.created_by_alias) == (str(_B), None)
    # A schedule created through `/mcp` names its caller too, here and in the CLI and web list.
    external = replace(row, created_by=f"external:{_B}")
    made = sdk_schedule_row(
        schedule_wire(external, owner=None, node="mini", alias_for=lambda _: None)
    )
    assert made.created_by_agent_uuid == str(_B)
    listed = entry_of(
        external, host="mini", scope_agent=None, scope_alias=None, creator_alias=None, running=False
    )
    assert listed.created_by_agent_uuid == str(_B)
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
