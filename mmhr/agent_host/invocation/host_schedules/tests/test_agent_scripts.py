"""A script schedule an Agent owns: where it runs, what is recorded, and when its owner is woken."""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Generator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import psutil
import pytest

from base.host.boundary.untyped import object_of
from base.native_process.ownership import OwnedProcess
from mmhr.agent_host.invocation.host_schedules.engine import operation_key
from mmhr.agent_host.invocation.host_schedules.plan import RunState, ScheduleTrigger
from mmhr.agent_host.invocation.host_schedules.run_files import (
    CLAIM_FILE,
    RUNS_FILE,
    write_claim,
)
from mmhr.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    RunRow,
    start_run,
)

from .engine_rig import OWNER, T0, Rig, exited, make_rig, settled

_EVERY = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=300)
_OK = "pass"
_BAD = "raise SystemExit('the feed is gone')"


@pytest.fixture
def rig(tmp_path: Path) -> Generator[Rig]:
    made = make_rig(tmp_path)
    yield made
    made.engine.stop()


def _script(text: str, *, timeout: int = 60, trigger: ScheduleTrigger = _EVERY) -> NewSchedule:
    return NewSchedule(
        name="poll",
        description=None,
        trigger=trigger,
        action="script",
        timeout_seconds=timeout,
        next_fire_at=T0,
        created_by=f"agent:{OWNER}",
        script_text=text,
    )


def _directory(rig: Rig, schedule_id: int) -> Path:
    return rig.databases.root / "workspaces" / str(OWNER) / "schedules" / str(schedule_id)


def _settle(rig: Rig, schedule_id: int) -> RunRow:
    return settled(rig.engine, OWNER, schedule_id)


def _next_round(rig: Rig, schedule_id: int) -> RunRow:
    rig.clock.at += timedelta(minutes=5)
    return _settle(rig, schedule_id)


def _rewrite(rig: Rig, schedule_id: int, text: str) -> None:
    with rig.databases.agent_transaction(OWNER, write=True) as conn:
        _ = conn.execute("UPDATE schedules SET script_text = ? WHERE id = ?", (text, schedule_id))


def test_a_script_runs_in_its_directory_of_the_owners_workspace(rig: Rig) -> None:
    script = """
import os
from pathlib import Path
state = Path("state.txt")
state.write_text((state.read_text() if state.exists() else "") + "x")
print(os.environ["MEIVA_AGENT_ID"], os.environ["MEIVA_SCHEDULE_ID"], len(state.read_text()))
print(os.environ["MEIVA_WORKSPACE"])
"""
    row = rig.engine.create(OWNER, _script(script))
    assert _settle(rig, row.id).state is RunState.SUCCEEDED
    assert _next_round(rig, row.id).state is RunState.SUCCEEDED
    directory = _directory(rig, row.id)
    assert (directory / "run.py").read_text() == script
    assert (
        directory / "latest.log"
    ).read_text() == f"{OWNER} {row.id} 2\n{directory.parent.parent}\n"
    assert len(rig.engine.runs(OWNER, row.id, limit=9)) == 2
    assert not (directory / CLAIM_FILE).exists()
    # Nothing to tell anyone: no turn started.
    assert rig.sink.sent == []


def test_a_host_owned_script_has_no_agent_workspace(rig: Rig) -> None:
    row = rig.engine.create(None, _script("import os; assert 'MEIVA_WORKSPACE' not in os.environ"))
    assert settled(rig.engine, None, row.id).state is RunState.SUCCEEDED


def test_the_same_id_of_the_machine_and_an_agent_are_two_schedules(rig: Rig) -> None:
    sleep = "import time; time.sleep(60)"
    of_agent = rig.engine.create(OWNER, _script(sleep))
    of_machine = rig.engine.create(None, _script(sleep))
    assert of_agent.id == of_machine.id
    _ = rig.engine.tick()
    assert rig.engine.snapshot(OWNER)[1] == rig.engine.snapshot(None)[1] == {of_agent.id}


def test_the_owner_is_woken_once_until_a_run_succeeds(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script(_BAD))
    assert _settle(rig, row.id).state is RunState.FAILED
    [(sender, target, key, content)] = rig.sink.sent
    assert (sender, target) == (str(OWNER), OWNER)
    assert key == f"{operation_key(OWNER, row.id, T0)}:failed"
    assert "poll" in content and "the feed is gone" in content
    assert "the feed is gone" in (rig.engine.read(OWNER, row.id).last_error or "")

    assert _next_round(rig, row.id).state is RunState.FAILED
    assert len(rig.sink.sent) == 1

    _rewrite(rig, row.id, _OK)
    assert _next_round(rig, row.id).state is RunState.SUCCEEDED
    assert rig.engine.read(OWNER, row.id).last_error is None
    _rewrite(rig, row.id, _BAD)
    assert _next_round(rig, row.id).state is RunState.FAILED
    assert len(rig.sink.sent) == 2


def test_a_restarted_host_does_not_repeat_the_notice(rig: Rig, tmp_path: Path) -> None:
    row = rig.engine.create(OWNER, _script(_BAD))
    _ = _settle(rig, row.id)
    rig.engine.stop()
    again = make_rig(tmp_path)
    again.clock.at = T0
    assert _next_round(again, row.id).state is RunState.FAILED
    assert again.sink.sent == []


def test_a_timeout_wakes_the_owner(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script("import time; time.sleep(60)", timeout=1))
    _ = rig.engine.tick()
    rig.clock.at = T0 + timedelta(seconds=2)
    assert _settle(rig, row.id).state is RunState.FAILED
    [(_, _, _, content)] = rig.sink.sent
    assert "timed out" in content


def test_a_script_that_cannot_start_wakes_the_owner_once(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script(_OK))
    # A file where the directory goes: nothing can be recorded there either.
    _directory(rig, row.id).parent.parent.mkdir(parents=True)
    _ = _directory(rig, row.id).parent.write_text("")
    for _ in range(3):
        _ = rig.engine.tick()
        rig.clock.at += timedelta(minutes=5)
    [(_, _, _, content)] = rig.sink.sent
    assert "poll" in content
    assert rig.engine.read(OWNER, row.id).last_error is not None


def test_a_notice_that_was_not_taken_is_sent_at_the_next_failure(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script(_BAD))
    rig.sink.failing[OWNER] = OSError("the inbox is locked")
    _ = _settle(rig, row.id)
    rig.sink.failing.clear()
    _ = _next_round(rig, row.id)
    assert len(rig.sink.sent) == 1


def test_an_older_release_refusal_does_not_hide_the_first_failure(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script(_BAD))
    with rig.databases.agent_transaction(OWNER, write=True) as conn:
        _ = conn.execute(
            "UPDATE schedules SET last_error = 'ValueError: an agent schedule cannot run a script'"
        )
    _ = _settle(rig, row.id)
    assert len(rig.sink.sent) == 1


def test_an_overrun_is_skipped_without_waking_the_owner(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script("import time; time.sleep(60)", timeout=3600))
    _ = rig.engine.tick()
    rig.clock.at = T0 + timedelta(minutes=5)
    _ = rig.engine.tick()
    assert (rig.engine.read(OWNER, row.id).last_error or "").startswith("overrun")
    assert len(rig.engine.runs(OWNER, row.id, limit=9)) == 1
    assert rig.sink.sent == []


def test_a_restart_runs_a_schedule_once_for_all_the_slots_it_missed(
    rig: Rig, tmp_path: Path
) -> None:
    row = rig.engine.create(OWNER, _script(_OK))
    _ = _settle(rig, row.id)
    rig.engine.stop()
    again = make_rig(tmp_path)
    again.clock.at = T0 + timedelta(hours=1, minutes=1)
    _ = _settle(again, row.id)
    _ = again.engine.tick()
    assert len(again.engine.runs(OWNER, row.id, limit=99)) == 2
    upcoming = again.engine.read(OWNER, row.id).next_fire_at
    assert upcoming is not None and upcoming > again.clock.at


def test_an_interrupted_run_is_no_failure(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script("import time; time.sleep(60)"))
    _ = rig.engine.tick()
    rig.engine.stop()
    [run] = rig.engine.runs(OWNER, row.id, limit=9)
    assert (run.state, run.error) == (RunState.INTERRUPTED, "host stopped")
    assert rig.sink.sent == []


def test_releasing_an_agent_ends_its_run_and_fires_nothing_more(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script("import time; time.sleep(60)"))
    _ = rig.engine.tick()
    [run] = rig.engine.runs(OWNER, row.id, limit=9)
    rig.engine.release(OWNER)
    assert not psutil.pid_exists(run.pgid)
    [run] = rig.engine.runs(OWNER, row.id, limit=9)
    assert run.state is RunState.INTERRUPTED
    rig.clock.at = T0 + timedelta(minutes=4, seconds=59)
    _ = rig.engine.tick()
    assert len(rig.engine.runs(OWNER, row.id, limit=9)) == 1


def test_an_agent_that_succeeded_elsewhere_is_told_of_a_new_failure_when_back(
    rig: Rig, tmp_path: Path
) -> None:
    row = rig.engine.create(OWNER, _script(_BAD))
    _ = _settle(rig, row.id)
    assert len(rig.sink.sent) == 1
    rig.engine.release(OWNER)

    elsewhere = make_rig(tmp_path)
    _rewrite(elsewhere, row.id, _OK)
    assert _next_round(elsewhere, row.id).state is RunState.SUCCEEDED
    elsewhere.engine.release(OWNER)

    _rewrite(rig, row.id, _BAD)
    rig.clock.at = elsewhere.clock.at
    assert _next_round(rig, row.id).state is RunState.FAILED
    assert len(rig.sink.sent) == 2


@pytest.fixture
def leftover() -> Generator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    # The system takes the exit status of a process whose Host is gone; here this process has to.
    reaper = threading.Thread(target=process.wait)
    reaper.start()
    yield process
    process.kill()
    reaper.join()


def _leave_running(rig: Rig, *, machine: bool, process: subprocess.Popen[bytes]) -> Path:
    """The records a killed Host leaves of a run whose process is `process`."""
    scope = None if machine else OWNER
    # The run must still be going when the engine stops, or it is recorded as succeeded.
    row = rig.engine.create(scope, _script("import time; time.sleep(60)"))
    directory = rig.engine.launch.work_root / str(row.id) if machine else _directory(rig, row.id)
    if machine:
        directory.mkdir(parents=True)
        with rig.databases.host_transaction(write=True) as conn:
            start_run(conn, row.id, T0, pgid=process.pid, now=T0)
    else:
        _ = rig.engine.run_now(OWNER, row.id)
        rig.engine.stop()
        runs = (directory / RUNS_FILE).read_text()
        _ = (directory / RUNS_FILE).write_text(
            runs.replace('"interrupted"', '"running"').replace('"host stopped"', "null")
        )
    write_claim(directory, "mini", OwnedProcess.capture(psutil.Process(process.pid)))
    return directory


@pytest.mark.parametrize("machine", [False, True])
def test_recover_ends_the_process_a_killed_host_left(
    rig: Rig, leftover: subprocess.Popen[bytes], machine: bool
) -> None:
    directory = _leave_running(rig, machine=machine, process=leftover)
    rig.engine.recover()
    assert leftover.wait(timeout=10) != 0
    [run] = rig.engine.runs(None if machine else OWNER, 1, limit=9)
    assert (run.state, run.error) == (RunState.INTERRUPTED, "host restarted")
    assert not (directory / CLAIM_FILE).exists()


def test_a_scope_whose_runs_are_unreadable_holds_up_no_other_and_starts_no_script(
    rig: Rig, leftover: subprocess.Popen[bytes]
) -> None:
    """The earlier run of the same schedule may still be alive, so its scripts wait until the scope
    was read; everything else goes on, and it is read again without a restart."""
    _ = _leave_running(rig, machine=False, process=leftover)
    row = rig.engine.create(None, _script(_OK))
    _rename_table(rig, "schedule_runs", "schedule_runs_away")

    rig.engine.recover()
    assert leftover.wait(timeout=10) != 0
    _ = rig.engine.tick()
    refused = rig.engine.read(None, row.id).last_error
    assert refused is not None and "no such table: schedule_runs" in refused
    assert not (rig.engine.launch.work_root / str(row.id)).exists()

    _rename_table(rig, "schedule_runs_away", "schedule_runs")
    rig.clock.at = T0 + timedelta(minutes=5)
    _ = rig.engine.tick()
    assert rig.engine.read(None, row.id).last_error is None
    [run] = rig.engine.runs(None, row.id, limit=9)
    assert run.state is RunState.RUNNING
    rig.engine.stop()


def test_an_agent_without_a_workspace_has_nothing_to_recover(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    def no_workspace(agent: UUID) -> Path:
        raise KeyError(agent)

    rig.engine.launch = replace(rig.engine.launch, agent_workspace=no_workspace)
    rig.engine.recover()
    _ = rig.engine.tick()
    assert "not recovered" not in caplog.text


def _rename_table(rig: Rig, name: str, to: str) -> None:
    with rig.databases.host_transaction(write=True) as conn:
        _ = conn.execute(f"ALTER TABLE {name} RENAME TO {to}")


@pytest.mark.parametrize("machine", [False, True])
@pytest.mark.parametrize("field", ["birth", "machine", "missing"])
def test_recover_spares_a_process_the_claim_does_not_prove(
    rig: Rig, leftover: subprocess.Popen[bytes], machine: bool, field: str
) -> None:
    directory = _leave_running(rig, machine=machine, process=leftover)
    identity = OwnedProcess.capture(psutil.Process(leftover.pid))
    match field:
        case "birth":
            earlier = OwnedProcess(
                identity.pid,
                identity.birth - 100,
                None if identity.starttime is None else identity.starttime - 1,
            )
            write_claim(directory, "mini", earlier)
        case "machine":
            write_claim(directory, "air", identity)
        case _:
            (directory / CLAIM_FILE).unlink()
    rig.engine.recover()
    assert leftover.poll() is None
    [run] = rig.engine.runs(None if machine else OWNER, 1, limit=9)
    assert run.state is RunState.INTERRUPTED


@pytest.mark.parametrize("damage", ["{", '{"runs": 3}', None])
def test_a_damaged_or_missing_run_record_does_not_stop_the_schedule(
    rig: Rig, tmp_path: Path, damage: str | None
) -> None:
    row = rig.engine.create(OWNER, _script(_OK))
    _ = _settle(rig, row.id)
    rig.engine.stop()
    path = _directory(rig, row.id) / RUNS_FILE
    if damage is None:
        path.unlink()
    else:
        _ = path.write_text(damage)
    again = make_rig(tmp_path)
    assert again.engine.runs(OWNER, row.id, limit=9) == ()
    again.clock.at = T0
    again.clock.at += timedelta(minutes=5)
    _ = again.engine.tick()
    assert _settle(again, row.id).state is RunState.SUCCEEDED


def test_a_history_with_an_instant_without_zone_reads_as_none(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script(_BAD))
    _ = _settle(rig, row.id)
    _ = rig.engine.set_enabled(OWNER, row.id, enabled=False)
    _ = rig.engine.set_enabled(OWNER, row.id, enabled=True)
    path = _directory(rig, row.id) / RUNS_FILE
    written = path.read_text()
    nominal = '"nominal_fire_at": "2026-12-18T10:00:00'
    assert f'{nominal}Z"' in written
    _ = path.write_text(written.replace(f'{nominal}Z"', f'{nominal}"'))
    assert _next_round(rig, row.id).state is RunState.FAILED
    assert rig.engine.read(OWNER, row.id).enabled


def test_a_script_that_removes_its_directory_goes_on_at_its_next_slot(rig: Rig) -> None:
    clean = "import os, shutil; shutil.rmtree(os.getcwd())"
    row = rig.engine.create(OWNER, _script(clean))
    _ = rig.engine.tick()
    exited(rig.engine, OWNER, row.id)
    _ = rig.engine.tick()
    [ended] = rig.engine.runs(OWNER, row.id, limit=9)
    assert (ended.nominal_fire_at, ended.state) == (T0, RunState.SUCCEEDED)
    _rewrite(rig, row.id, _OK)
    assert _next_round(rig, row.id).state is RunState.SUCCEEDED
    assert rig.engine.read(OWNER, row.id).last_error is None


def test_a_run_is_registered_with_its_owner(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script("import time; time.sleep(60)"))
    _ = rig.engine.tick()
    [run] = rig.engine.runs(OWNER, row.id, limit=9)
    slot = rig.engine.running_slot(run.pgid)
    assert slot is not None
    assert (slot.owner, slot.schedule_id, slot.nominal) == (OWNER, row.id, T0)
    assert os.getpgid(run.pgid) == run.pgid


def test_the_run_record_holds_no_absolute_path(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script(_OK))
    _ = _settle(rig, row.id)
    raw = (_directory(rig, row.id) / RUNS_FILE).read_text()
    assert str(rig.databases.root) not in raw
    with rig.databases.agent_transaction(OWNER, write=False) as conn:
        stored = object_of(conn.execute("SELECT * FROM schedules").fetchall)
    assert str(rig.databases.root) not in repr(stored)
