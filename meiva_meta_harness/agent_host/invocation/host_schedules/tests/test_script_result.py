"""Contract and engine tests for `ScheduleRunResult`, runner, concurrency cap, and breaker."""

from __future__ import annotations

import json
import sys
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import psutil
import pytest
from pydantic import ValidationError

from base.api_contracts.host.schedule_capability import ScheduleRunResult
from base.clock import SYSTEM_TIMERS
from base.host.env.processes import ProcessHomes
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva_meta_harness.agent_host.invocation.host_schedules.contracts import run_view_of
from meiva_meta_harness.agent_host.invocation.host_schedules.engine import (
    LOG_FILE,
    HostScheduleEngine,
    ScheduleNotFoundError,
    ScriptLaunch,
    operation_key,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import RunState, ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.run_files import RESULTS_DIR
from meiva_meta_harness.agent_host.invocation.host_schedules.script_result import (
    AGENT_FAILURE_BREAKER_THRESHOLD,
    DEFAULT_MAX_CONCURRENT_SCRIPTS,
    consecutive_failures,
    decide_script_outcome,
    resolve_wake_target,
    should_defer_for_concurrency,
    should_trip_circuit_breaker,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.store import NewSchedule, RunRow
from meiva_meta_harness.domain.inbox.host_write import MessageNotDeliveredError

from .engine_rig import OWNER, T0, Rig, exited, make_rig, settled, wait_until

_OTHER = UUID("0190a000-0000-7000-8000-00000000f002")
_CREATOR = UUID("0190a000-0000-7000-8000-00000000f003")
_EVERY = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=300)


@pytest.fixture
def rig(tmp_path: Path) -> Generator[Rig]:
    made = make_rig(tmp_path)
    yield made
    made.engine.stop()


def _script(
    text: str,
    *,
    name: str = "poll",
    target: UUID | None = None,
    created_by: str | None = f"agent:{OWNER}",
    timeout: int = 60,
    trigger: ScheduleTrigger = _EVERY,
) -> NewSchedule:
    return NewSchedule(
        name=name,
        description=None,
        trigger=trigger,
        action="script",
        timeout_seconds=timeout,
        next_fire_at=T0,
        created_by=created_by,
        target_agent_uuid=None if target is None else str(target),
        script_text=text,
    )


def _wait_idle(engine: HostScheduleEngine, scope: UUID | None, schedule_id: int) -> None:
    def look() -> bool | None:
        _ = engine.tick()
        return schedule_id not in engine.snapshot(scope)[1] or None

    _ = wait_until(look, lambda: "the schedule is still running")


def _results_files(rig: Rig) -> list[Path]:
    results = rig.engine.launch.work_root / RESULTS_DIR
    return list(results.iterdir()) if results.exists() else []


def _run_row(state: RunState, offset_minutes: int) -> RunRow:
    stamp = T0 + timedelta(minutes=offset_minutes)
    return RunRow(1, stamp, state, 100, stamp, None if state is RunState.RUNNING else stamp, None)


def test_schedule_run_result_factories_and_validation() -> None:
    assert ScheduleRunResult.noop() == ScheduleRunResult(action="continue")
    assert ScheduleRunResult.noop(note="quiet").note == "quiet"
    assert ScheduleRunResult.wake("alert") == ScheduleRunResult(action="continue", message="alert")
    assert ScheduleRunResult.wake("done", stop=True).action == "stop"
    assert ScheduleRunResult.wake("done", cancel=True).action == "cancel"
    assert ScheduleRunResult.stop(note="pause") == ScheduleRunResult(action="stop", note="pause")
    assert ScheduleRunResult.cancel(note="end") == ScheduleRunResult(action="cancel", note="end")

    with pytest.raises(ValueError, match="mutually exclusive"):
        _ = ScheduleRunResult.wake("hi", stop=True, cancel=True)
    with pytest.raises(ValueError, match="non-empty"):
        _ = ScheduleRunResult.wake("   ")
    with pytest.raises(ValidationError):
        _ = ScheduleRunResult.model_validate({"action": "continue", "message": "  "})
    with pytest.raises(ValidationError):
        _ = ScheduleRunResult.model_validate({"action": "unknown"})
    with pytest.raises(ValidationError):
        _ = ScheduleRunResult.model_validate({"action": "continue", "extra": 1})


def test_decide_script_outcome() -> None:
    valid_json = ScheduleRunResult.wake("boom", cancel=True).model_dump_json().encode()
    failed = decide_script_outcome(returncode=1, raw_result=valid_json, read_error=None)
    assert failed.state is RunState.FAILED and failed.result is None
    assert "exit status 1" in (failed.error or "")

    unreadable = decide_script_outcome(returncode=0, raw_result=None, read_error="PermissionError")
    assert unreadable.state is RunState.FAILED and "PermissionError" in (unreadable.error or "")

    absent = decide_script_outcome(returncode=0, raw_result=None, read_error=None)
    assert absent.state is RunState.SUCCEEDED and absent.result == ScheduleRunResult.noop()

    malformed = decide_script_outcome(returncode=0, raw_result=b"{bad", read_error=None)
    assert malformed.state is RunState.FAILED and "invalid schedule result" in (
        malformed.error or ""
    )

    ok = decide_script_outcome(returncode=0, raw_result=valid_json, read_error=None)
    assert ok.state is RunState.SUCCEEDED and ok.result == ScheduleRunResult.wake(
        "boom", cancel=True
    )


def test_resolve_wake_target_and_concurrency() -> None:
    assert (
        resolve_wake_target(target_agent_uuid=str(_OTHER), owner=OWNER, creator_uuid=str(_CREATOR))
        == _OTHER
    )
    assert resolve_wake_target(target_agent_uuid=None, owner=OWNER, creator_uuid=str(_CREATOR)) == (
        OWNER
    )
    assert resolve_wake_target(target_agent_uuid=None, owner=None, creator_uuid=str(_CREATOR)) == (
        _CREATOR
    )
    assert resolve_wake_target(target_agent_uuid=None, owner=None, creator_uuid=None) is None
    assert not should_defer_for_concurrency(active_scripts=5, max_concurrent=6)
    assert should_defer_for_concurrency(active_scripts=6, max_concurrent=6)


def test_consecutive_failures_and_circuit_breaker() -> None:
    runs = (
        _run_row(RunState.RUNNING, 6),
        _run_row(RunState.FAILED, 5),
        _run_row(RunState.FAILED, 4),
        _run_row(RunState.FAILED, 3),
        _run_row(RunState.FAILED, 2),
        _run_row(RunState.FAILED, 1),
        _run_row(RunState.SUCCEEDED, 0),
    )
    states = tuple(run.state for run in runs)
    assert consecutive_failures(states) == 5
    assert should_trip_circuit_breaker(is_agent_schedule=True, states=states)
    assert not should_trip_circuit_breaker(is_agent_schedule=False, states=states)
    broken = (_run_row(RunState.FAILED, 2).state, _run_row(RunState.INTERRUPTED, 1).state)
    assert consecutive_failures(broken) == 1
    assert not should_trip_circuit_breaker(is_agent_schedule=True, states=broken)


def test_noop_does_not_wake_and_surfaces_note(rig: Rig) -> None:
    script = """
from meiva.schedules import ScheduleRunResult

def run():
    print("stdout stays in log only")
    return ScheduleRunResult.noop(note="all clear")
"""
    row = rig.engine.create(OWNER, _script(script))
    run = settled(rig.engine, OWNER, row.id)
    assert run.state is RunState.SUCCEEDED
    assert run.error == "all clear"
    assert run_view_of(run).note == "all clear"
    assert rig.sink.sent == []
    after = rig.engine.read(OWNER, row.id)
    assert after.enabled and after.last_error is None
    assert _results_files(rig) == []


def test_wake_stop_and_wake_cancel_are_atomic(rig: Rig) -> None:
    stop_script = """
from meiva.schedules import ScheduleRunResult

def run():
    return ScheduleRunResult.wake("threshold hit", stop=True, note="stopping")
"""
    stopping = rig.engine.create(OWNER, _script(stop_script, name="stopper"))
    run = settled(rig.engine, OWNER, stopping.id)
    assert run.state is RunState.SUCCEEDED
    stopped = rig.engine.read(OWNER, stopping.id)
    assert not stopped.enabled and stopped.next_fire_at is None and stopped.last_error is None
    assert rig.sink.sent == [
        (str(OWNER), OWNER, operation_key(OWNER, stopping.id, T0), "threshold hit")
    ]

    cancel_script = """
from meiva.schedules import ScheduleRunResult

def run():
    return ScheduleRunResult.wake("done now", cancel=True)
"""
    cancelling = rig.engine.create(OWNER, _script(cancel_script, name="canceller"))
    _wait_idle(rig.engine, OWNER, cancelling.id)
    with pytest.raises(ScheduleNotFoundError):
        _ = rig.engine.read(OWNER, cancelling.id)
    assert rig.sink.sent[-1] == (
        str(OWNER),
        OWNER,
        operation_key(OWNER, cancelling.id, T0),
        "done now",
    )
    assert _results_files(rig) == []


def test_stop_and_cancel_without_wake_do_not_message(rig: Rig) -> None:
    stop_row = rig.engine.create(
        OWNER,
        _script(
            "from meiva.schedules import ScheduleRunResult\ndef run():\n"
            "    return ScheduleRunResult.stop(note='quiet stop')\n",
            name="quiet-stop",
        ),
    )
    assert settled(rig.engine, OWNER, stop_row.id).state is RunState.SUCCEEDED
    assert not rig.engine.read(OWNER, stop_row.id).enabled

    cancel_row = rig.engine.create(
        None,
        _script(
            "from meiva.schedules import ScheduleRunResult\ndef run():\n"
            "    return ScheduleRunResult.cancel(note='quiet cancel')\n",
            name="quiet-cancel",
            created_by="release",
        ),
    )
    _wait_idle(rig.engine, None, cancel_row.id)
    with pytest.raises(ScheduleNotFoundError):
        _ = rig.engine.read(None, cancel_row.id)
    assert rig.sink.sent == []


def test_wake_target_resolution_on_agent_and_node_schedules(rig: Rig) -> None:
    wake_script = """
from meiva.schedules import ScheduleRunResult

def run():
    return ScheduleRunResult.wake("hello target", cancel=True)
"""
    targeted_agent = rig.engine.create(OWNER, _script(wake_script, target=_OTHER, name="a-target"))
    _wait_idle(rig.engine, OWNER, targeted_agent.id)
    assert rig.sink.sent[-1] == (
        str(OWNER),
        _OTHER,
        operation_key(OWNER, targeted_agent.id, T0),
        "hello target",
    )

    creator_node = rig.engine.create(
        None, _script(wake_script, created_by=f"external:{_CREATOR}", name="n-creator")
    )
    _wait_idle(rig.engine, None, creator_node.id)
    assert rig.sink.sent[-1] == (
        "node",
        _CREATOR,
        operation_key(None, creator_node.id, T0),
        "hello target",
    )

    orphan_node = rig.engine.create(None, _script(wake_script, created_by="release", name="orphan"))
    _wait_idle(rig.engine, None, orphan_node.id)
    # Without a target or creator, wake fails without deleting the schedule or sending.
    still_here = rig.engine.read(None, orphan_node.id)
    assert still_here.enabled and "requires a target agent" in (still_here.last_error or "")
    assert len(rig.sink.sent) == 2


def test_failed_wake_delivery_never_cancels_or_stops(rig: Rig) -> None:
    rig.sink.failing[_OTHER] = OSError("inbox temporarily unavailable")
    script = """
from meiva.schedules import ScheduleRunResult

def run():
    return ScheduleRunResult.wake("must not vanish", cancel=True)
"""
    row = rig.engine.create(OWNER, _script(script, target=_OTHER))
    run = settled(rig.engine, OWNER, row.id)
    assert run.state is RunState.FAILED
    assert "wake delivery failed" in (run.error or "")
    after = rig.engine.read(OWNER, row.id)
    assert after.enabled
    assert not [s for s in rig.sink.sent if s[3] == "must not vanish"]
    assert [s[2] for s in rig.sink.sent] == [f"{operation_key(OWNER, row.id, T0)}:failed"]


def test_invalid_return_async_run_crash_timeout_and_bad_json_never_wake_or_cancel(
    rig: Rig,
) -> None:
    bad_return = rig.engine.create(
        OWNER,
        _script(
            "def run():\n    return {'action': 'continue'}\n",
            name="bad-return",
        ),
    )
    run = settled(rig.engine, OWNER, bad_return.id)
    assert run.state is RunState.FAILED and "TypeError" in (run.error or "")
    assert "ScheduleRunResult" in (run.error or "")

    async_run = rig.engine.create(
        OWNER,
        _script(
            "async def run():\n    return None\n",
            name="async-run",
        ),
    )
    run = settled(rig.engine, OWNER, async_run.id)
    assert run.state is RunState.FAILED and "synchronous" in (run.error or "")

    crash_after_write = rig.engine.create(
        OWNER,
        _script(
            "import os\nfrom pathlib import Path\n"
            "from meiva.schedules import ScheduleRunResult\n"
            "Path(os.environ['MEIVA_SCHEDULE_RESULT_PATH']).write_text("
            "ScheduleRunResult.wake('poison', cancel=True).model_dump_json())\n"
            "raise SystemExit(2)\n",
            name="crash-after-write",
        ),
    )
    run = settled(rig.engine, OWNER, crash_after_write.id)
    assert run.state is RunState.FAILED and rig.engine.read(OWNER, crash_after_write.id).enabled

    timeout_after_write = rig.engine.create(
        OWNER,
        _script(
            "import os, time\nfrom pathlib import Path\n"
            "from meiva.schedules import ScheduleRunResult\n"
            "Path(os.environ['MEIVA_SCHEDULE_RESULT_PATH']).write_text("
            "ScheduleRunResult.wake('late', cancel=True).model_dump_json())\n"
            "time.sleep(60)\n",
            name="timeout-after-write",
            timeout=1,
        ),
    )
    _ = rig.engine.tick()
    rig.clock.at = T0 + timedelta(seconds=2)
    run = settled(rig.engine, OWNER, timeout_after_write.id)
    assert run.state is RunState.FAILED and "timed out" in (run.error or "")
    assert rig.engine.read(OWNER, timeout_after_write.id).enabled

    bad_json = rig.engine.create(
        OWNER,
        _script(
            "import os\nfrom pathlib import Path\n"
            "Path(os.environ['MEIVA_SCHEDULE_RESULT_PATH']).write_text('{bad')\n",
            name="bad-json",
        ),
    )
    run = settled(rig.engine, OWNER, bad_json.id)
    assert run.state is RunState.FAILED and "invalid schedule result" in (run.error or "")
    assert rig.engine.read(OWNER, bad_json.id).enabled
    assert not [s for s in rig.sink.sent if s[3] in {"poison", "late"}]
    assert _results_files(rig) == []


def test_imperative_script_importing_subprocess_run_and_main_guard(rig: Rig) -> None:
    imperative = rig.engine.create(
        None,
        _script(
            "from subprocess import run\n"
            "assert callable(run)\n"
            "print('ScheduleRunResult.wake(\"ignored\")')\n",
            name="imperative",
            created_by="release",
        ),
    )
    assert settled(rig.engine, None, imperative.id).state is RunState.SUCCEEDED
    log = rig.engine.launch.work_root / str(imperative.id) / LOG_FILE
    assert "ignored" in log.read_text()
    assert rig.sink.sent == []

    guarded = rig.engine.create(
        OWNER,
        _script(
            "from meiva.schedules import ScheduleRunResult\n"
            "def run():\n"
            "    return ScheduleRunResult.noop(note='from run')\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(99)\n",
            name="guarded",
        ),
    )
    run = settled(rig.engine, OWNER, guarded.id)
    assert run.state is RunState.SUCCEEDED and run.error == "from run"


def test_a_script_keeps_its_own_future_imports(rig: Rig) -> None:
    script = "def f(x: int) -> None: ...\nassert f.__annotations__ == {'x': int, 'return': None}"
    row = rig.engine.create(OWNER, _script(script))
    run = settled(rig.engine, OWNER, row.id)
    assert (run.state, run.error) == (RunState.SUCCEEDED, None)


def test_legacy_run_helper_signatures_and_zero_arg_defaults(rig: Rig) -> None:
    positional_helper = rig.engine.create(
        None,
        _script(
            "def run(target, command):\n"
            "    return f'{target}:{command}'\n"
            "if __name__ == '__main__':\n"
            "    print(run('host', 'echo ok'))\n",
            name="pos-helper",
            created_by="release",
        ),
    )
    pos_run = settled(rig.engine, None, positional_helper.id)
    assert pos_run.state is RunState.SUCCEEDED and pos_run.error is None
    pos_log = rig.engine.launch.work_root / str(positional_helper.id) / LOG_FILE
    assert "host:echo ok" in pos_log.read_text()

    kwonly_helper = rig.engine.create(
        None,
        _script(
            "def run(*, cmd):\n"
            "    return cmd\n"
            "if __name__ == '__main__':\n"
            "    print(run(cmd='kw-ok'))\n",
            name="kw-helper",
            created_by="release",
        ),
    )
    kw_run = settled(rig.engine, None, kwonly_helper.id)
    assert kw_run.state is RunState.SUCCEEDED and kw_run.error is None
    kw_log = rig.engine.launch.work_root / str(kwonly_helper.id) / LOG_FILE
    assert "kw-ok" in kw_log.read_text()

    async_helper = rig.engine.create(
        None,
        _script(
            "async def run(target, command):\n"
            "    return f'{target}:{command}'\n"
            "if __name__ == '__main__':\n"
            "    print('async-helper-main')\n",
            name="async-helper",
            created_by="release",
        ),
    )
    async_run = settled(rig.engine, None, async_helper.id)
    assert async_run.state is RunState.SUCCEEDED and async_run.error is None
    async_log = rig.engine.launch.work_root / str(async_helper.id) / LOG_FILE
    assert "async-helper-main" in async_log.read_text()

    default_entry = rig.engine.create(
        OWNER,
        _script(
            "from meiva.schedules import ScheduleRunResult\n"
            "def run(opt=1) -> ScheduleRunResult:\n"
            "    return ScheduleRunResult.noop(note=f'opt={opt}')\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(99)\n",
            name="default-entry",
        ),
    )
    default_run = settled(rig.engine, OWNER, default_entry.id)
    assert default_run.state is RunState.SUCCEEDED and default_run.error == "opt=1"

    last_is_helper = rig.engine.create(
        None,
        _script(
            "from meiva.schedules import ScheduleRunResult\n"
            "def run() -> ScheduleRunResult:\n"
            "    return ScheduleRunResult.wake('wrong')\n"
            "def run(target, command):\n"
            "    return f'{target}:{command}'\n"
            "if __name__ == '__main__':\n"
            "    print(run('last', 'helper'))\n",
            name="last-helper",
            created_by="release",
        ),
    )
    last_helper_run = settled(rig.engine, None, last_is_helper.id)
    assert last_helper_run.state is RunState.SUCCEEDED and last_helper_run.error is None
    last_helper_log = rig.engine.launch.work_root / str(last_is_helper.id) / LOG_FILE
    assert "last:helper" in last_helper_log.read_text()

    last_is_entry = rig.engine.create(
        OWNER,
        _script(
            "from meiva.schedules import ScheduleRunResult\n"
            "def run(target, command):\n"
            "    return f'{target}:{command}'\n"
            "def run() -> ScheduleRunResult:\n"
            "    return ScheduleRunResult.noop(note='last wins')\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(99)\n",
            name="last-entry",
        ),
    )
    last_entry_run = settled(rig.engine, OWNER, last_is_entry.id)
    assert last_entry_run.state is RunState.SUCCEEDED and last_entry_run.error == "last wins"

    assert rig.sink.sent == []


def test_concurrency_cap_defers_excess_scripts_without_blocking_messages(tmp_path: Path) -> None:
    made = make_rig(tmp_path)
    engine = HostScheduleEngine(
        made.databases,
        made.sink,
        made.engine.launch,
        made.clock,
        SYSTEM_TIMERS,
        SYSTEM_PROCESS_CONTROL,
        max_concurrent_scripts=2,
    )
    engine.recover()
    try:
        assert DEFAULT_MAX_CONCURRENT_SCRIPTS == 6
        with pytest.raises(ValueError, match="max_concurrent_scripts"):
            _ = HostScheduleEngine(
                made.databases,
                made.sink,
                made.engine.launch,
                made.clock,
                SYSTEM_TIMERS,
                SYSTEM_PROCESS_CONTROL,
                max_concurrent_scripts=0,
            )
        sleep = "import time; time.sleep(60)"
        scripts = [engine.create(OWNER, _script(sleep, name=f"s-{i}")) for i in range(4)]
        msg = engine.create(
            OWNER,
            NewSchedule(
                name="urgent-msg",
                description=None,
                trigger=_EVERY,
                action="message",
                timeout_seconds=60,
                next_fire_at=T0,
                created_by=f"agent:{OWNER}",
                target_agent_uuid=str(_OTHER),
                message="must fire",
            ),
        )
        _ = engine.tick()
        running = engine.snapshot(OWNER)[1]
        assert len(running) == 2
        assert running == {scripts[0].id, scripts[1].id}
        assert made.sink.sent == [
            (str(OWNER), _OTHER, operation_key(OWNER, msg.id, T0), "must fire")
        ]
        # Deferred scripts stay due at T0 with no overrun error.
        for deferred in scripts[2:]:
            row = engine.read(OWNER, deferred.id)
            assert row.next_fire_at == T0 and row.last_error is None
    finally:
        engine.stop()


def test_agent_script_circuit_breaker_and_node_exemption(rig: Rig) -> None:
    assert AGENT_FAILURE_BREAKER_THRESHOLD == 5
    agent_row = rig.engine.create(OWNER, _script("raise SystemExit(1)", name="flaky-agent"))
    for attempt in range(1, AGENT_FAILURE_BREAKER_THRESHOLD):
        assert settled(rig.engine, OWNER, agent_row.id).state is RunState.FAILED
        assert rig.engine.read(OWNER, agent_row.id).enabled
        rig.clock.at += timedelta(minutes=5)
        assert attempt < 5

    # Fifth consecutive failure trips the circuit breaker and sends one :circuit_open notice.
    assert settled(rig.engine, OWNER, agent_row.id).state is RunState.FAILED
    disabled = rig.engine.read(OWNER, agent_row.id)
    assert not disabled.enabled and disabled.next_fire_at is None
    assert "circuit breaker tripped" in (disabled.last_error or "")
    keys = [entry[2] for entry in rig.sink.sent]
    assert keys == [
        f"{operation_key(OWNER, agent_row.id, T0)}:failed",
        f"{operation_key(OWNER, agent_row.id, T0)}:circuit_open",
    ]

    # Node schedules are never auto-disabled by the breaker.
    node_row = rig.engine.create(
        None, _script("raise SystemExit(1)", name="flaky-node", created_by="release")
    )
    for _ in range(AGENT_FAILURE_BREAKER_THRESHOLD + 1):
        rig.clock.at += timedelta(minutes=5)
        assert settled(rig.engine, None, node_row.id).state is RunState.FAILED
        assert rig.engine.read(None, node_row.id).enabled


@pytest.mark.parametrize("why", ["the host stops", "the notice is not taken"])
def test_the_breaker_opens_only_once_its_owner_is_told(rig: Rig, tmp_path: Path, why: str) -> None:
    row = rig.engine.create(OWNER, _script("raise SystemExit(1)"))
    for _ in range(AGENT_FAILURE_BREAKER_THRESHOLD - 1):
        _fail_next_slot(rig, row.id)
    if why == "the host stops":
        upcoming = rig.engine.read(OWNER, row.id).next_fire_at
        assert upcoming is not None
        rig.clock.at = upcoming
        _ = rig.engine.tick()
        exited(rig.engine, OWNER, row.id)
        rig.engine.stop()
        now = rig.clock.at + timedelta(minutes=5)
        rig = make_rig(tmp_path)
        rig.clock.at = now
    else:
        rig.sink.failing[OWNER] = MessageNotDeliveredError("no answer")
        _fail_next_slot(rig, row.id)
        rig.sink.failing.clear()
    assert rig.engine.read(OWNER, row.id).enabled
    assert not [key for _, _, key, _ in rig.sink.sent if key.endswith(":circuit_open")]

    _fail_next_slot(rig, row.id)
    _assert_breaker_tripped(rig, row.id)
    assert len([key for _, _, key, _ in rig.sink.sent if key.endswith(":circuit_open")]) == 1


def test_recover_cleans_orphaned_result_files(rig: Rig) -> None:
    results = rig.engine.launch.work_root / RESULTS_DIR
    results.mkdir(mode=0o700, parents=True, exist_ok=True)
    orphan = results / "stale.json"
    _ = orphan.write_text(json.dumps({"action": "cancel"}), encoding="utf-8")
    rig.engine.recover()
    assert not orphan.exists()
    assert rig.sink.sent == []


def test_runner_accepts_result_path_env_in_isolated_node_mode(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    launch = ScriptLaunch(
        interpreter=Path(sys.executable),
        environ={"PATH": "/usr/bin:/bin"},
        homes=ProcessHomes(tmp_path, tmp_path / "node", home),
        node="mini",
        sdk_socket=tmp_path / "host.sock",
        work_root=tmp_path / "node-schedules",
        agent_workspace=lambda agent: tmp_path / str(agent),
    )
    made = make_rig(tmp_path)
    engine = HostScheduleEngine(
        made.databases, made.sink, launch, made.clock, SYSTEM_TIMERS, SYSTEM_PROCESS_CONTROL
    )
    engine.recover()
    try:
        row = engine.create(
            None,
            _script(
                "from meiva.schedules import ScheduleRunResult\n"
                "def run():\n"
                "    return ScheduleRunResult.wake('isolated ok', cancel=True)\n",
                target=_OTHER,
                created_by="release",
            ),
        )
        _wait_idle(engine, None, row.id)
        with pytest.raises(ScheduleNotFoundError):
            _ = engine.read(None, row.id)
        assert made.sink.sent == [("node", _OTHER, operation_key(None, row.id, T0), "isolated ok")]
    finally:
        engine.stop()


def test_runner_write_followed_by_atexit_nonzero_fails_closed(rig: Rig) -> None:
    script = """
import atexit
import os
from meiva.schedules import ScheduleRunResult

atexit.register(lambda: os._exit(2))

def run():
    return ScheduleRunResult.wake("poison-atexit", cancel=True)
"""
    row = rig.engine.create(OWNER, _script(script, name="atexit-crash"))
    run = settled(rig.engine, OWNER, row.id)
    assert run.state is RunState.FAILED
    assert rig.engine.read(OWNER, row.id).enabled
    assert not [s for s in rig.sink.sent if s[3] == "poison-atexit"]
    assert _results_files(rig) == []


def test_concurrency_cap_releases_slot_when_mixed_node_and_agent_script_crashes(
    tmp_path: Path,
) -> None:
    made = make_rig(tmp_path)
    engine = HostScheduleEngine(
        made.databases,
        made.sink,
        made.engine.launch,
        made.clock,
        SYSTEM_TIMERS,
        SYSTEM_PROCESS_CONTROL,
        max_concurrent_scripts=2,
    )
    engine.recover()
    gate = tmp_path / "release-crash"
    try:
        node_crash = engine.create(
            None,
            _script(
                "import time\nfrom pathlib import Path\n"
                f"gate = Path({str(gate)!r})\n"
                "while not gate.exists():\n    time.sleep(0.02)\n"
                "raise SystemExit(3)\n",
                name="node-crash",
                created_by="release",
            ),
        )
        agent_sleep = engine.create(
            OWNER,
            _script("import time; time.sleep(60)", name="agent-sleep"),
        )
        later = T0 + timedelta(seconds=1)
        node_deferred = engine.create(
            None,
            NewSchedule(
                name="node-deferred",
                description=None,
                trigger=_EVERY,
                action="script",
                timeout_seconds=60,
                next_fire_at=later,
                created_by="release",
                script_text=(
                    "from meiva.schedules import ScheduleRunResult\n"
                    "def run():\n    return ScheduleRunResult.noop(note='node-ran')\n"
                ),
            ),
        )
        agent_deferred = engine.create(
            OWNER,
            NewSchedule(
                name="agent-deferred",
                description=None,
                trigger=_EVERY,
                action="script",
                timeout_seconds=60,
                next_fire_at=later,
                created_by=f"agent:{OWNER}",
                script_text="import time; time.sleep(60)",
            ),
        )
        _ = engine.tick()
        assert engine.snapshot(None)[1] == {node_crash.id}
        assert engine.snapshot(OWNER)[1] == {agent_sleep.id}

        made.clock.at = later
        _ = engine.tick()
        for deferred_scope, deferred_id in ((None, node_deferred.id), (OWNER, agent_deferred.id)):
            deferred = engine.read(deferred_scope, deferred_id)
            assert deferred.next_fire_at == later and deferred.last_error is None

        _ = gate.write_text("go", encoding="utf-8")

        def crash_released_its_slot() -> bool | None:
            _ = engine.tick()
            crash_runs = engine.runs(None, node_crash.id, limit=1)
            next_runs = engine.runs(None, node_deferred.id, limit=1)
            return (
                bool(crash_runs)
                and crash_runs[0].state is RunState.FAILED
                and bool(next_runs)
                and next_runs[0].state is RunState.SUCCEEDED
            ) or None

        _ = wait_until(
            crash_released_its_slot,
            lambda: "deferred node script did not run after crash released slot",
        )

        assert engine.runs(None, node_deferred.id, limit=1)[0].error == "node-ran"
        # After node_deferred finishes and releases its slot again, agent_deferred takes it.
        assert engine.snapshot(None)[1] == frozenset()
        assert engine.snapshot(OWNER)[1] == {agent_sleep.id, agent_deferred.id}
    finally:
        engine.stop()


def _fail_next_slot(rig: Rig, schedule_id: int) -> None:
    upcoming = rig.engine.read(OWNER, schedule_id).next_fire_at
    assert upcoming is not None
    rig.clock.at = upcoming
    assert settled(rig.engine, OWNER, schedule_id).state is RunState.FAILED


def _assert_breaker_tripped(rig: Rig, schedule_id: int) -> None:
    row = rig.engine.read(OWNER, schedule_id)
    assert not row.enabled
    assert "circuit breaker tripped" in (row.last_error or "")


def test_manual_reenable_after_circuit_breaker_resets_failure_streak(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _script("raise SystemExit(1)", name="flaky-reset"))
    for _ in range(AGENT_FAILURE_BREAKER_THRESHOLD):
        _fail_next_slot(rig, row.id)
    _assert_breaker_tripped(rig, row.id)

    reenabled = rig.engine.set_enabled(OWNER, row.id, enabled=True)
    assert reenabled.enabled
    assert reenabled.last_error is None
    assert len(rig.engine.runs(OWNER, row.id, limit=10)) == AGENT_FAILURE_BREAKER_THRESHOLD

    for _ in range(AGENT_FAILURE_BREAKER_THRESHOLD - 1):
        _fail_next_slot(rig, row.id)
        assert rig.engine.read(OWNER, row.id).enabled

    _fail_next_slot(rig, row.id)
    _assert_breaker_tripped(rig, row.id)
    breaker_keys = [key for _, _, key, _ in rig.sink.sent if key.endswith(":circuit_open")]
    assert len(breaker_keys) == len(set(breaker_keys)) == 2


def test_stop_terminates_script_process_group_without_orphan_grandchild(
    rig: Rig, tmp_path: Path
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    row = rig.engine.create(OWNER, _script(script, name="spawns-child"))
    _ = rig.engine.tick()
    [run] = rig.engine.runs(OWNER, row.id, limit=1)
    # The file exists before its text does.
    grandchild_pid = int(
        wait_until(
            lambda: (pid_file.exists() and pid_file.read_text(encoding="utf-8")) or None,
            lambda: "grandchild pid file was not written",
        )
    )
    assert psutil.pid_exists(grandchild_pid)

    rig.engine.stop()

    _ = wait_until(
        lambda: not (psutil.pid_exists(run.pgid) or psutil.pid_exists(grandchild_pid)) or None,
        lambda: "script leader or grandchild survived engine.stop()",
    )
    [ended] = rig.engine.runs(OWNER, row.id, limit=1)
    assert (ended.state, ended.error) == (RunState.INTERRUPTED, "host stopped")
