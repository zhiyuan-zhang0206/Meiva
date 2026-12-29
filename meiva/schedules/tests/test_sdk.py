"""`meiva.schedules` speaks the host SDK socket: a child process with a host connection sends the
requests a real listener records; local validation fails before anything is sent."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.host.capabilities.host_capability_wire import (
    CreateSchedule,
    ManageSchedule,
    ScheduleWritten,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.daemon.tests.host_sdk_stub import host_sdk_stub
from meiva import schedules

_CHILD = Path(__file__).with_name("child_schedule_calls.py")


def _row() -> schedules.Schedule:
    return schedules.Schedule(
        id=7,
        name="nightly",
        description=None,
        script=None,
        message="Check CI.",
        enabled=True,
        status="scheduled",
        last_error=None,
        created_at=datetime(2026, 12, 17, tzinfo=UTC),
        updated_at=datetime(2026, 12, 17, tzinfo=UTC),
        machine="mini",
        created_by_agent_uuid="0190a000-0000-7000-8000-000000000001",
        created_by_alias=42,
        target_agent_uuid="0190a000-0000-7000-8000-000000000001",
        target_alias=42,
        trigger_kind="every",
        run_at=None,
        cron_expr=None,
        interval_seconds=60,
        timezone="UTC",
        timeout_seconds=600,
        next_launch_at=datetime(2026, 12, 17, 0, 1, tzinfo=UTC),
    )


def _answer(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    if isinstance(request, (CreateSchedule, ManageSchedule)):
        return ScheduleWritten(row=_row())
    return HostSDKRefusal(reason="invalid_request")


def _run(environ: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — the test's own interpreter and script
        [sys.executable, str(_CHILD)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"PATH": os.defpath, **environ},
    )


def test_create_and_lifecycle_calls_are_host_requests() -> None:
    with host_sdk_stub(_answer) as stub:
        done = _run(stub.environ)
    assert done.returncode == 0, done.stderr
    create, once, by_text, by_uuid, by_alias_text, *scripts, a, b, c, d = stub.requests
    actions = (a, b, c, d)
    assert create == CreateSchedule(
        name="nightly", trigger_kind="every", message="Check CI.", interval_seconds=60
    )
    assert isinstance(once, CreateSchedule)
    assert (once.run_at, once.target) == (datetime(2026, 12, 18, 9, tzinfo=UTC), 9)
    named = UUID("0190a000-0000-7000-8000-000000000009")
    assert [
        r.target for r in (by_text, by_uuid, by_alias_text) if isinstance(r, CreateSchedule)
    ] == [
        named,
        named,
        9,
    ]
    assert [
        (r.trigger_kind, r.script, r.target) for r in scripts if isinstance(r, CreateSchedule)
    ] == [
        ("every", "print(1)", None),
        ("every", "print(4)", 9),
        ("cron", "print(2)", None),
        ("at", "print(3)", None),
    ]
    assert [(a.schedule_id, a.operation) for a in actions if isinstance(a, ManageSchedule)] == [
        (7, "disable"),
        (7, "enable"),
        (7, "run_now"),
        (7, "cancel"),
    ]


def test_a_process_without_a_host_connection_is_refused() -> None:
    done = _run({})
    assert done.returncode != 0
    assert "meiva.schedules requires an active node host SDK socket" in done.stderr


def test_sdk_rejects_invalid_local_inputs_before_transport() -> None:
    with pytest.raises(ValueError, match="at least 30"):
        _ = schedules.every(29, name="too-fast", message="wake")
    for script, message in ((None, None), ("print(1)", "wake")):
        with pytest.raises(ValueError, match="exactly one of script or message"):
            _ = schedules.every(60, name="unclear", script=script, message=message)
    assert "ScheduleRunResult" in schedules.__all_for_meiva__
    assert schedules.ScheduleRunResult.noop().action == "continue"
    with pytest.raises(ValueError, match="timezone-aware"):
        _ = schedules.at(
            datetime(2026, 11, 17),  # noqa: DTZ001 — the naive instant is the input under test
            name="naive",
            message="wake",
        )


@pytest.mark.parametrize("seconds", [0, 86_401, 10**12])
def test_a_time_limit_no_run_may_have_is_refused_before_it_is_sent(seconds: int) -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        _ = schedules.every(300, name="poll", script="pass", timeout_seconds=seconds)
