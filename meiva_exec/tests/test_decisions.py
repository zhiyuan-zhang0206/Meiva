from pathlib import Path

from meiva_exec.decisions import (
    CRASH_LIMIT,
    CRASH_WINDOW_S,
    CrashWindow,
    Stop,
    killed_by,
    poll_stop,
    unit_argv,
    unit_environment,
)
from meiva_exec.protocol import KilledBy, UnitKind
from meiva_exec.supervisor import health_component


def _beat(
    *,
    now: float = 0.0,
    deadline: float = 100.0,
    cancel_requested: bool = False,
    shutdown_requested: bool = False,
) -> Stop | None:
    return poll_stop(
        now=now,
        deadline=deadline,
        cancel_requested=cancel_requested,
        shutdown_requested=shutdown_requested,
    )


def test_a_quiet_beat_inside_the_deadline_only_waits() -> None:
    assert _beat(now=0.1) is None


def test_the_deadline_stops_the_run_only_once_passed() -> None:
    assert _beat(now=100.0, deadline=100.0) is None
    assert _beat(now=100.01, deadline=100.0) is Stop.DEADLINE


def test_cancel_outranks_the_deadline_and_shutdown_outranks_both() -> None:
    assert _beat(cancel_requested=True) is Stop.CANCEL
    assert _beat(now=200.0, cancel_requested=True) is Stop.CANCEL
    assert _beat(now=200.0, cancel_requested=True, shutdown_requested=True) is Stop.SHUTDOWN


def test_each_stop_names_what_killed_the_unit() -> None:
    assert killed_by(None) is KilledBy.NONE
    assert killed_by(Stop.DEADLINE) is KilledBy.TIMEOUT
    assert killed_by(Stop.CANCEL) is KilledBy.CANCEL
    assert killed_by(Stop.SHUTDOWN) is KilledBy.CANCEL


def test_an_exec_run_is_a_fresh_isolated_interpreter_of_the_execution_host() -> None:
    argv = unit_argv(UnitKind.EXEC_RUN, "/source/.venv/bin/python")

    assert argv[:5] == ("/source/.venv/bin/python", "-I", "-B", "-X", "utf8")
    assert argv[-1].endswith(".child")


def test_a_unit_outside_the_checkout_cannot_reach_its_venv(tmp_path: Path) -> None:
    source = tmp_path / "source"
    env = {"VIRTUAL_ENV": str(source / ".venv"), "PATH": "/bin"}

    inside = unit_environment(env, cwd=source / "pkg", source_root=source)
    worktree = unit_environment(env, cwd=source / ".worktrees" / "task", source_root=source)
    elsewhere = unit_environment(env, cwd=tmp_path / "workspace", source_root=source)
    system = unit_environment(env, cwd=tmp_path / "workspace", source_root=None)

    assert inside == env
    assert "VIRTUAL_ENV" not in worktree
    assert elsewhere == {"PATH": "/bin"}
    assert system == env
    assert env["VIRTUAL_ENV"] == str(source / ".venv")


def test_the_crash_window_counts_only_recent_deaths() -> None:
    window = CrashWindow()
    for second in range(CRASH_LIMIT - 1):
        window = window.record(float(second))
    assert not window.exhausted

    late = window.record(CRASH_WINDOW_S + 10.0)
    assert not late.exhausted
    assert late.deaths == (CRASH_WINDOW_S + 10.0,)

    assert window.record(float(CRASH_LIMIT)).exhausted


def test_a_crash_loop_turns_the_health_component_down() -> None:
    assert health_component(failed=False, deaths=())["status"] == "ok"
    assert health_component(failed=False, deaths=(1.0,))["status"] == "ok"
    down = health_component(failed=True, deaths=(1.0,) * CRASH_LIMIT)
    assert down["status"] == "down"
    assert "not respawned" in str(down["detail"])
