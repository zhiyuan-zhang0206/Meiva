from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from services.agent_runner.agent_host.invocation.host_schedules.plan import (
    FireDecision,
    RunObservation,
    RunState,
    RunVerdict,
    ScheduleTrigger,
    decide_fire,
    settle_run,
)
from services.agent_runner.agent_host.invocation.host_schedules.triggers import (
    advance,
    first_fire,
    validate_trigger,
)

_NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


def _cron(expr: str, zone: str = "Asia/Shanghai") -> ScheduleTrigger:
    return ScheduleTrigger(kind="cron", timezone=zone, cron_expr=expr)


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "at", "timezone": "UTC"},
        {"kind": "at", "timezone": "UTC", "run_at": _NOW, "interval_seconds": 60},
        {"kind": "every", "timezone": "UTC", "interval_seconds": 29},
        {"kind": "every", "timezone": "UTC", "interval_seconds": 60, "run_at": _NOW},
        {"kind": "cron", "timezone": "Mars/Base", "cron_expr": "0 3 * * *"},
        {"kind": "cron", "timezone": "", "cron_expr": "0 3 * * *"},
    ],
)
def test_malformed_triggers_are_refused(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _ = ScheduleTrigger.model_validate(fields)


def test_an_unparseable_cron_expression_is_refused_before_it_is_stored() -> None:
    with pytest.raises(ValueError, match="invalid cron expression"):
        validate_trigger(_cron("not a cron"))
    validate_trigger(_cron("0 3 * * *"))


def test_cron_reads_its_own_zone_across_a_dst_change() -> None:
    trigger = _cron("0 3 * * *", zone="America/New_York")
    first = first_fire(trigger, now=datetime(2026, 3, 6, 12, 0, tzinfo=UTC))
    second = advance(trigger, nominal=first, now=first)
    third = advance(trigger, nominal=second or first, now=second or first)
    assert (first, second, third) == (
        datetime(2026, 3, 7, 8, 0, tzinfo=UTC),
        datetime(2026, 3, 8, 7, 0, tzinfo=UTC),
        datetime(2026, 3, 9, 7, 0, tzinfo=UTC),
    )


def test_at_fires_once_and_a_past_at_fires_at_once() -> None:
    trigger = ScheduleTrigger(kind="at", timezone="UTC", run_at=_NOW - timedelta(hours=1))
    assert first_fire(trigger, now=_NOW) == _NOW - timedelta(hours=1)
    assert advance(trigger, nominal=_NOW - timedelta(hours=1), now=_NOW) is None


def test_catch_up_fires_once_and_never_replays_missed_slots() -> None:
    trigger = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=600)
    missed = _NOW - timedelta(hours=10)
    assert advance(trigger, nominal=missed, now=_NOW) == _NOW + timedelta(minutes=10)
    daily = _cron("0 9 * * *")
    three_days_late = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)
    assert advance(daily, nominal=three_days_late, now=_NOW) == datetime(
        2026, 12, 19, 1, 0, tzinfo=UTC
    )


@pytest.mark.parametrize(
    ("next_fire_at", "running", "expected"),
    [
        (None, False, FireDecision.NOT_DUE),
        (_NOW + timedelta(seconds=1), False, FireDecision.NOT_DUE),
        (_NOW, False, FireDecision.FIRE),
        (_NOW, True, FireDecision.SKIP_OVERRUN),
        (_NOW - timedelta(days=2), False, FireDecision.FIRE),
    ],
)
def test_fire_decision(
    next_fire_at: datetime | None, running: bool, expected: FireDecision
) -> None:
    assert decide_fire(next_fire_at=next_fire_at, running=running, now=_NOW) is expected


def _observe(
    *,
    alive: bool,
    returncode: int | None = None,
    past_deadline: bool = False,
    restarted: bool = False,
) -> RunVerdict | None:
    return settle_run(
        RunObservation(
            group_alive=alive,
            past_deadline=past_deadline,
            host_restarted=restarted,
            returncode=returncode,
        )
    )


def test_a_live_run_keeps_running_until_its_deadline() -> None:
    assert _observe(alive=True) is None
    assert _observe(alive=True, past_deadline=True) == RunVerdict(
        kill=True, state=RunState.FAILED, error="timed out"
    )


@pytest.mark.parametrize("alive", [True, False], ids=["live-group", "ended"])
def test_a_run_never_outlives_the_host_that_started_it(alive: bool) -> None:
    assert _observe(alive=alive, restarted=True) == RunVerdict(
        kill=alive, state=RunState.INTERRUPTED, error="host restarted"
    )


def test_an_ended_run_settles_by_its_exit_status() -> None:
    assert _observe(alive=False, returncode=0) == RunVerdict(kill=False, state=RunState.SUCCEEDED)
    assert _observe(alive=False, returncode=3) == RunVerdict(
        kill=False, state=RunState.FAILED, error="exit status 3"
    )
