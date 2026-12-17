"""Pure decisions of the host capability service."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from base.agents.incarnation.host_capability_wire import CreateSchedule, MemoryHit
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.decisions import (
    ScheduleSpec,
    require_local_machine,
    schedule_spec,
    schedule_target,
    sdk_schedule_row,
    trigger_kind_of,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.reads import (
    BORN_CHAIN_MAX_DEPTH,
    ancestor_path,
    memory_hits,
)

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


def test_the_target_defaults_to_the_creator_and_machine_to_the_local_node() -> None:
    spec = ScheduleSpec(name="n", trigger_kind="every", message="m", interval_seconds=60)
    assert schedule_target(spec, _A) == str(_A)
    with pytest.raises(ValueError, match="target_agent is required"):
        _ = schedule_target(spec, None)
    require_local_machine(spec, "mini")
    named = ScheduleSpec(name="n", trigger_kind="every", message="m", target=7, machine=" air ")
    assert schedule_target(named, None) == 7
    with pytest.raises(ValueError, match="this host is mini"):
        require_local_machine(named, "mini")


def test_unknown_trigger_kinds_fail_fast() -> None:
    assert trigger_kind_of("cron") == "cron"
    with pytest.raises(ValueError, match="trigger_kind must be one of"):
        _ = trigger_kind_of("hourly")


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
