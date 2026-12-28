"""A fire that fails: a one-shot is tried again until it is delivered, and its owner hears of it."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

import psutil
import pytest

from meiva_meta_harness.agent_host.invocation.host_schedules.engine import operation_key
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import (
    RETRY_WINDOW,
    RunState,
    ScheduleTrigger,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.run_records import AgentRuns
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    RUNS_KEPT,
    NewSchedule,
    RunRow,
    finish_run,
    start_run,
)
from meiva_meta_harness.domain.inbox.host_write import (
    MessageNotDeliveredError,
    MessageRefusedError,
    MessageTooLargeError,
)

from . import crash_after_launch
from .engine_rig import OWNER, T0, WAIT_S, Rig, exited, make_rig, settled

_TARGET = UUID("0190a000-0000-7000-8000-00000000f002")
_CALLER = UUID("0190a000-0000-7000-8000-00000000f003")
_AT = ScheduleTrigger(kind="at", timezone="UTC", run_at=T0)
_EVERY = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=3600)
_AWAY = MessageNotDeliveredError("Not delivered: machine air cannot be reached.")


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return make_rig(tmp_path)


def _message(trigger: ScheduleTrigger = _AT) -> NewSchedule:
    return NewSchedule(
        name="ping",
        description=None,
        trigger=trigger,
        action="message",
        timeout_seconds=60,
        next_fire_at=T0,
        created_by=f"agent:{OWNER}",
        target_agent_uuid=str(_TARGET),
        message="wake up",
    )


def _script(text: str) -> NewSchedule:
    return replace(
        _message(), action="script", target_agent_uuid=None, message=None, script_text=text
    )


def _next_try(rig: Rig, schedule_id: int) -> datetime:
    """Move the clock to the next fire, tick, and return when that was."""
    upcoming = rig.engine.read(OWNER, schedule_id).next_fire_at
    assert upcoming is not None
    rig.clock.at = max(upcoming, rig.clock.at)
    _ = rig.engine.tick()
    return rig.clock.at


def test_a_one_shot_is_delivered_once_its_target_is_back(rig: Rig) -> None:
    rig.sink.failing[_TARGET] = _AWAY
    row = rig.engine.create(OWNER, _message())
    _ = rig.engine.tick()

    waiting = rig.engine.read(OWNER, row.id)
    assert waiting.enabled and waiting.next_fire_at == T0 + timedelta(seconds=30)
    assert waiting.last_fired_at is None
    assert "cannot be reached" in (waiting.last_error or "")
    assert "tried again at 2026-12-18T10:00:30Z" in (waiting.last_error or "")

    rig.sink.failing.clear()
    _ = _next_try(rig, row.id)
    assert rig.sink.sent == [(str(OWNER), _TARGET, operation_key(OWNER, row.id, T0), "wake up")]
    done = rig.engine.read(OWNER, row.id)
    assert not done.enabled and done.last_error is None and done.last_fired_at == rig.clock.at


def test_a_restarted_host_goes_on_trying(rig: Rig, tmp_path: Path) -> None:
    rig.sink.failing[_TARGET] = _AWAY
    row = rig.engine.create(OWNER, _message())
    for _ in range(4):
        _ = _next_try(rig, row.id)
    upcoming = rig.engine.read(OWNER, row.id).next_fire_at

    again = make_rig(tmp_path)
    again.clock.at = rig.clock.at
    _ = again.engine.tick()
    assert again.sink.sent == []
    assert again.engine.read(OWNER, row.id).next_fire_at == upcoming
    _ = _next_try(again, row.id)
    assert [key for _, _, key, _ in again.sink.sent] == [operation_key(OWNER, row.id, T0)]


def test_a_lost_receipt_does_not_deliver_twice(rig: Rig) -> None:
    rig.sink.lose_receipt = True
    row = rig.engine.create(OWNER, _message())
    _ = rig.engine.tick()
    rig.sink.lose_receipt = False
    _ = _next_try(rig, row.id)
    assert len(rig.sink.sent) == 1
    assert not rig.engine.read(OWNER, row.id).enabled


def _notices(rig: Rig) -> list[str]:
    return [content for _, _, key, content in rig.sink.sent if key.endswith(":failed")]


def test_a_one_shot_is_given_up_after_its_window_and_the_owner_is_told(rig: Rig) -> None:
    rig.sink.failing[_TARGET] = _AWAY
    row = rig.engine.create(OWNER, _message())
    tries = 0
    while rig.engine.read(OWNER, row.id).enabled:
        assert _notices(rig) == []
        _ = _next_try(rig, row.id)
        tries += 1
    assert rig.clock.at - T0 == RETRY_WINDOW
    assert tries < 60
    [notice] = _notices(rig)
    assert "ping" in notice and str(_TARGET) in notice and "cannot be reached" in notice
    assert "now stopped" in notice
    assert "cannot be reached" in (rig.engine.read(OWNER, row.id).last_error or "")


@pytest.mark.parametrize(
    "refusal", [MessageRefusedError("Not delivered: refused"), MessageTooLargeError("too long")]
)
def test_a_refused_one_shot_is_not_tried_again(rig: Rig, refusal: Exception) -> None:
    rig.sink.failing[_TARGET] = refusal
    row = rig.engine.create(OWNER, _message())
    _ = rig.engine.tick()
    assert not rig.engine.read(OWNER, row.id).enabled
    assert len(_notices(rig)) == 1


def test_a_one_shot_missed_for_longer_than_its_window_is_still_tried_once(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _message())
    rig.clock.at = T0 + RETRY_WINDOW * 3
    _ = rig.engine.tick()
    assert [target for _, target, _, _ in rig.sink.sent] == [_TARGET]
    assert not rig.engine.read(OWNER, row.id).enabled


def test_starting_a_stopped_one_shot_sends_it_anew_with_a_new_window(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _message())
    _ = rig.engine.tick()
    rig.clock.at = T0 + RETRY_WINDOW * 2
    rig.sink.failing[_TARGET] = _AWAY
    _ = rig.engine.set_enabled(OWNER, row.id, enabled=True)
    _ = rig.engine.tick()
    assert rig.engine.read(OWNER, row.id).enabled
    rig.sink.failing.clear()
    _ = _next_try(rig, row.id)
    assert [key for _, _, key, _ in rig.sink.sent] == [
        operation_key(OWNER, row.id, T0),
        operation_key(OWNER, row.id, T0 + RETRY_WINDOW * 2),
    ]


def test_starting_a_one_shot_that_is_being_tried_keeps_its_key(rig: Rig) -> None:
    rig.sink.lose_receipt = True
    row = rig.engine.create(OWNER, _message())
    _ = rig.engine.tick()
    rig.sink.lose_receipt = False
    rig.clock.at = T0 + timedelta(seconds=5)
    _ = rig.engine.set_enabled(OWNER, row.id, enabled=True)
    _ = rig.engine.tick()
    assert len(rig.sink.sent) == 1
    assert not rig.engine.read(OWNER, row.id).enabled


def test_a_one_shot_script_waits_for_a_run_started_by_hand(rig: Rig) -> None:
    rig.clock.at = T0 - timedelta(minutes=1)
    slow = replace(_script("import time; time.sleep(60)"), timeout_seconds=3600)
    row = rig.engine.create(OWNER, slow)
    _ = rig.engine.run_now(OWNER, row.id)
    rig.clock.at = T0
    _ = rig.engine.tick()
    waiting = rig.engine.read(OWNER, row.id)
    assert waiting.enabled and (waiting.last_error or "").startswith("overrun")
    rig.engine.release(OWNER)
    rig.clock.at = T0 + timedelta(minutes=6)
    _ = rig.engine.tick()
    assert T0 in [run.nominal_fire_at for run in rig.engine.runs(OWNER, row.id, limit=9)]
    rig.engine.stop()


def test_a_script_whose_cursor_was_not_stored_does_not_run_twice(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script("pass"))
    _ = rig.engine.tick()
    rig.engine.stop()
    with rig.databases.agent_transaction(OWNER, write=True) as conn:
        _ = conn.execute(
            "UPDATE schedules SET enabled = 1, next_fire_at = run_at WHERE id = ?", (row.id,)
        )
    rig.clock.at = T0 + timedelta(minutes=6)
    _ = rig.engine.tick()
    assert len(rig.engine.runs(OWNER, row.id, limit=9)) == 1
    assert not rig.engine.read(OWNER, row.id).enabled


def test_a_recurring_message_that_starts_to_fail_wakes_its_owner_once(
    rig: Rig, tmp_path: Path
) -> None:
    rig.sink.failing[_TARGET] = _AWAY
    row = rig.engine.create(OWNER, _message(_EVERY))
    _ = _next_try(rig, row.id)
    [notice] = _notices(rig)
    assert "keeps its times" in notice
    assert rig.engine.read(OWNER, row.id).next_fire_at == T0 + timedelta(hours=1)

    again = make_rig(tmp_path)
    again.clock.at = rig.clock.at
    again.sink.failing[_TARGET] = _AWAY
    _ = _next_try(again, row.id)
    assert _notices(again) == []

    again.sink.failing.clear()
    _ = _next_try(again, row.id)
    again.sink.failing[_TARGET] = _AWAY
    _ = _next_try(again, row.id)
    assert len(_notices(again)) == 1


@pytest.mark.parametrize("creator", [f"external:{_CALLER}", "release", None])
def test_a_machine_schedule_wakes_the_caller_that_created_it(rig: Rig, creator: str | None) -> None:
    rig.sink.failing[_TARGET] = _AWAY
    _ = rig.engine.create(None, replace(_message(_EVERY), created_by=creator))
    _ = rig.engine.tick()
    told = [target for _, target, _, _ in rig.sink.sent]
    assert told == ([_CALLER] if creator == f"external:{_CALLER}" else [])


@pytest.mark.parametrize(("moment", "written"), [("before", ""), ("after", "x")])
def test_a_one_shot_script_whose_host_died_at_its_start_is_over_and_reported(
    tmp_path: Path, moment: str, written: str
) -> None:
    effects = tmp_path / "effects"
    effects.touch()
    died = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "meiva_meta_harness.agent_host.invocation.host_schedules.tests.crash_after_launch",
            str(tmp_path),
            str(effects),
            moment,
        ],
        capture_output=True,
        timeout=WAIT_S,
        check=False,
    )
    assert died.returncode == crash_after_launch.DIED, died.stderr.decode()

    again = make_rig(tmp_path)
    _ = again.engine.tick()
    [run] = again.engine.runs(OWNER, 1, limit=9)
    assert run.state is RunState.INTERRUPTED
    over = again.engine.read(OWNER, 1)
    assert not over.enabled and over.last_fired_at is None
    assert "may have run" in (over.last_error or "")
    assert len(_notices(again)) == 1
    assert effects.read_text() == written


def test_a_script_that_was_never_started_is_tried_again(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script("pass"))
    interpreter = rig.engine.launch.interpreter
    rig.engine.launch = replace(rig.engine.launch, interpreter=Path("/nonexistent/python"))
    _ = rig.engine.tick()
    assert rig.engine.read(OWNER, row.id).enabled
    assert rig.engine.runs(OWNER, row.id, limit=9) == ()

    rig.engine.launch = replace(rig.engine.launch, interpreter=interpreter)
    _ = _next_try(rig, row.id)
    assert _settled(rig, row.id).state is RunState.SUCCEEDED


def _settled(rig: Rig, schedule_id: int) -> RunRow:
    """The only run of the schedule, once it is over."""
    _ = settled(rig.engine, OWNER, schedule_id)
    [run] = rig.engine.runs(OWNER, schedule_id, limit=9)
    return run


def test_a_script_stopped_after_its_launch_is_over_and_its_owner_is_told(rig: Rig) -> None:
    started: list[int] = []

    def refuse(pid: int, _run: object) -> None:
        started.append(pid)
        raise RuntimeError("no capability service")

    rig.engine.register_process = refuse
    row = rig.engine.create(OWNER, _script("import time; time.sleep(60)"))
    _ = rig.engine.tick()
    assert not psutil.pid_exists(started[0])
    assert not rig.engine.read(OWNER, row.id).enabled
    [run] = rig.engine.runs(OWNER, row.id, limit=9)
    assert run.state is RunState.FAILED
    [notice] = _notices(rig)
    assert "may have run" in notice


def test_a_directory_that_cannot_be_written_for_a_while_does_not_end_a_one_shot(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script("pass"))
    directory = rig.engine.log_file(OWNER, row.id).parent
    directory.mkdir(parents=True)
    directory.chmod(0o500)
    try:
        _ = rig.engine.tick()
    finally:
        directory.chmod(0o700)
    waiting = rig.engine.read(OWNER, row.id)
    assert waiting.enabled and "PermissionError" in (waiting.last_error or "")
    _ = _next_try(rig, row.id)
    assert _settled(rig, row.id).state is RunState.SUCCEEDED


def test_the_owner_of_a_failed_one_shot_is_told_once_it_can_be_reached(
    rig: Rig, tmp_path: Path
) -> None:
    row = rig.engine.create(None, replace(_message(), created_by=f"external:{_CALLER}"))
    rig.sink.failing[_TARGET] = MessageRefusedError("refused")
    rig.sink.failing[_CALLER] = _AWAY
    _ = rig.engine.tick()
    assert not rig.engine.read(None, row.id).enabled

    again = make_rig(tmp_path)
    again.clock.at = T0 + timedelta(hours=2)
    again.sink.lose_receipt = True
    _ = again.engine.tick()
    again.sink.lose_receipt = False
    for _ in range(3):
        again.clock.at += timedelta(hours=1)
        _ = again.engine.tick()
    [notice] = _notices(again)
    assert "refused" in notice


def test_a_one_shot_stopped_by_hand_is_no_failure(rig: Rig) -> None:
    rig.sink.failing[_TARGET] = _AWAY
    row = rig.engine.create(OWNER, _message())
    _ = rig.engine.tick()
    _ = rig.engine.set_enabled(OWNER, row.id, enabled=False)
    rig.clock.at = T0 + timedelta(hours=2)
    _ = rig.engine.tick()
    assert rig.sink.sent == []


def test_stopping_and_starting_a_one_shot_that_is_being_tried_keeps_its_key(rig: Rig) -> None:
    rig.sink.lose_receipt = True
    row = rig.engine.create(OWNER, _message())
    _ = rig.engine.tick()
    rig.sink.lose_receipt = False
    rig.clock.at = T0 + timedelta(seconds=5)
    _ = rig.engine.set_enabled(OWNER, row.id, enabled=False)
    _ = rig.engine.set_enabled(OWNER, row.id, enabled=True)
    _ = rig.engine.tick()
    assert len(rig.sink.sent) == 1


def test_starting_a_refused_one_shot_makes_it_due_anew_and_tells_of_a_new_refusal(
    rig: Rig,
) -> None:
    rig.sink.failing[_TARGET] = MessageRefusedError("refused")
    row = rig.engine.create(OWNER, _message())
    _ = rig.engine.tick()
    rig.clock.at = T0 + timedelta(minutes=1)
    _ = rig.engine.set_enabled(OWNER, row.id, enabled=True)
    _ = rig.engine.tick()
    assert rig.engine.read(OWNER, row.id).trigger.run_at == rig.clock.at
    assert len(_notices(rig)) == 2


def test_a_new_outage_is_told_when_nothing_could_be_written_at_the_success(rig: Rig) -> None:
    rig.sink.failing[_TARGET] = _AWAY
    row = rig.engine.create(OWNER, _message(_EVERY))
    _ = _next_try(rig, row.id)
    directory = rig.engine.log_file(OWNER, row.id).parent
    directory.chmod(0o500)
    try:
        rig.sink.failing.clear()
        _ = _next_try(rig, row.id)
        rig.sink.failing[_TARGET] = _AWAY
        _ = _next_try(rig, row.id)
        _ = _next_try(rig, row.id)
    finally:
        directory.chmod(0o700)
    assert len(_notices(rig)) == 2


def test_a_notice_whose_receipt_was_lost_is_not_delivered_again(rig: Rig) -> None:
    rig.sink.failing[_TARGET] = _AWAY
    rig.sink.lose_receipt = True
    row = rig.engine.create(OWNER, _message(_EVERY))
    _ = _next_try(rig, row.id)
    rig.sink.lose_receipt = False
    _ = _next_try(rig, row.id)
    assert len(_notices(rig)) == 1


def test_a_notice_that_could_not_be_recorded_is_not_delivered_again_after_a_restart(
    rig: Rig, tmp_path: Path
) -> None:
    row = rig.engine.create(OWNER, _message(_EVERY))
    directory = rig.engine.log_file(OWNER, row.id).parent
    directory.mkdir(parents=True)
    directory.chmod(0o500)
    try:
        rig.sink.failing[_TARGET] = _AWAY
        _ = _next_try(rig, row.id)
    finally:
        directory.chmod(0o700)
    assert len(_notices(rig)) == 1

    again = make_rig(tmp_path)
    again.sink.sent.extend(rig.sink.sent)
    again.sink.failing[_TARGET] = _AWAY
    _ = _next_try(again, row.id)
    assert len(_notices(again)) == 1


def test_the_last_success_outlives_the_runs_that_are_kept(rig: Rig) -> None:
    row = rig.engine.create(OWNER, replace(_script("pass"), trigger=_EVERY))
    assert _settled(rig, row.id).state is RunState.SUCCEEDED
    records = AgentRuns(rig.engine.log_file(OWNER, row.id).parent.parent)
    for slot in range(1, RUNS_KEPT + 5):
        at = T0 + timedelta(minutes=slot)
        records.start(RunRow(row.id, at, RunState.FAILED, 2, at, at, "exit status 1"))
    kept = records.recent(row.id, limit=RUNS_KEPT)
    assert len(kept) == RUNS_KEPT
    assert kept[-1].nominal_fire_at == T0 and kept[-1].state is RunState.SUCCEEDED


def test_a_machine_script_that_keeps_failing_is_reported_once(rig: Rig, tmp_path: Path) -> None:
    status = tmp_path / "status"
    script = _script(f"raise SystemExit(int(open({str(status)!r}).read()))")
    row = rig.engine.create(None, replace(script, trigger=_EVERY, created_by=f"external:{_CALLER}"))
    for code in (0, 1):
        _ = status.write_text(str(code))
        _ = settled(rig.engine, None, row.id)
        rig.clock.at += timedelta(hours=1)
    assert len(rig.sink.sent) == 1
    with rig.databases.host_transaction(write=True) as conn:
        for minute in range(RUNS_KEPT):
            at = T0 + timedelta(hours=1, minutes=1 + minute)
            start_run(conn, row.id, at, pgid=2, now=at)
            finish_run(conn, row.id, at, state=RunState.FAILED, error="exit status 1", now=at)
    assert settled(rig.engine, None, row.id).state is RunState.FAILED
    kept = rig.engine.runs(None, row.id, limit=RUNS_KEPT + 9)
    assert len(kept) == RUNS_KEPT and kept[-1].state is RunState.SUCCEEDED
    assert len(rig.sink.sent) == 1


@pytest.mark.parametrize("how", ["stopped", "killed", "moved"])
def test_a_one_shot_script_cut_short_by_its_host_is_reported_and_not_repeated(
    rig: Rig, tmp_path: Path, how: str
) -> None:
    row = rig.engine.create(OWNER, _script("import time; time.sleep(60)"))
    _ = rig.engine.tick()
    assert not rig.engine.read(OWNER, row.id).enabled
    if how == "stopped":
        rig.engine.stop()
    elif how == "moved":
        rig.engine.release(OWNER)

    again = make_rig(tmp_path)
    again.clock.at = T0 + timedelta(minutes=1)
    _ = again.engine.tick()
    [notice] = _notices(again)
    assert "may have done part of its work" in notice
    [run] = again.engine.runs(OWNER, row.id, limit=9)
    assert run.state is RunState.INTERRUPTED
    rig.engine.stop()


@pytest.mark.parametrize("how", ["stopped", "moved"])
@pytest.mark.parametrize(
    ("script", "state", "notices"),
    [("pass", RunState.SUCCEEDED, 0), ("raise SystemExit(3)", RunState.FAILED, 1)],
)
def test_a_script_that_ended_before_its_host_stopped_keeps_its_outcome(
    rig: Rig, tmp_path: Path, how: str, script: str, state: RunState, notices: int
) -> None:
    row = rig.engine.create(OWNER, _script(script))
    _ = rig.engine.tick()
    exited(rig.engine, OWNER, row.id)
    if how == "stopped":
        rig.engine.stop()
    else:
        rig.engine.release(OWNER)
    assert rig.sink.sent == []

    again = make_rig(tmp_path)
    again.clock.at = T0 + timedelta(minutes=1)
    _ = again.engine.tick()
    [run] = again.engine.runs(OWNER, row.id, limit=9)
    assert run.state is state
    assert (again.engine.read(OWNER, row.id).last_error is None) == (notices == 0)
    assert len(_notices(again)) == notices


def test_a_success_that_could_not_be_recorded_at_once_still_ends_the_outage(
    rig: Rig, tmp_path: Path
) -> None:
    status = tmp_path / "status"
    script = f"raise SystemExit(int(open({str(status)!r}).read()))"
    row = rig.engine.create(OWNER, replace(_script(script), trigger=_EVERY))
    directory = rig.engine.log_file(OWNER, row.id).parent

    def run_once(code: int, *, writable: bool = True) -> None:
        _ = status.write_text(str(code))
        _ = _next_try(rig, row.id)
        exited(rig.engine, OWNER, row.id)
        directory.chmod(0o700 if writable else 0o500)
        try:
            _ = rig.engine.tick()
        finally:
            directory.chmod(0o700)

    run_once(0)
    run_once(1)
    assert len(_notices(rig)) == 1
    run_once(0, writable=False)
    assert rig.engine.read(OWNER, row.id).last_error is None
    run_once(1)
    assert len(_notices(rig)) == 2
    states = [run.state for run in rig.engine.runs(OWNER, row.id, limit=9)]
    assert states == [RunState.FAILED, RunState.SUCCEEDED, RunState.FAILED, RunState.SUCCEEDED]


def test_an_agent_that_leaves_does_not_silence_the_failure_of_another(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, agents=(OWNER, _TARGET))
    _ = rig.engine.create(OWNER, _script("import time; time.sleep(60)"))
    failing = replace(_script("raise SystemExit(7)"), trigger=_EVERY)
    other = rig.engine.create(_TARGET, failing)
    _ = rig.engine.tick()
    exited(rig.engine, _TARGET, other.id)
    rig.engine.release(OWNER)
    _ = rig.engine.tick()
    [run] = rig.engine.runs(_TARGET, other.id, limit=9)
    assert run.state is RunState.FAILED
    assert [target for _, target, _, _ in rig.sink.sent] == [_TARGET]
