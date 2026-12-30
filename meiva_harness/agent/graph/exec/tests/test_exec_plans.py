from pathlib import Path

import pytest

from base.agents.messages.inbound import InterruptReason
from base.tests.agent_ids import agent_uuid
from meiva_harness.agent.graph.exec._child_boundary import ParentFacts, plan_child_launch
from meiva_harness.agent.graph.exec._dispatch import (
    SYSTEM_HALT_NOTE,
    DispatchKind,
    plan_dispatch,
)
from meiva_harness.agent.graph.exec._poll import Stop, poll_stop
from meiva_harness.agent.graph.exec._result import (
    ExecCancelled,
    ExecChildError,
    ExecCompacted,
    ExecCrashed,
    ExecDone,
    ExecLifecycle,
    ExecLifecycleKind,
    ExecTimedOut,
)
from meiva_harness.messages.kwargs import ExecStatus


def test_a_finished_run_continues_the_turn() -> None:
    plan = plan_dispatch(ExecDone(output="hello\n"))

    assert (plan.kind, plan.halted, plan.status) == (
        DispatchKind.DONE,
        False,
        ExecStatus.COMPLETED,
    )
    assert plan.body == "hello\n"
    assert plan.compact_summary is None


def test_a_timeout_is_feedback_not_a_halt() -> None:
    plan = plan_dispatch(ExecTimedOut(output="part\n"))

    assert (plan.kind, plan.halted, plan.status) == (
        DispatchKind.TIMED_OUT,
        False,
        ExecStatus.TIMED_OUT,
    )
    assert plan.timed_out and not plan.cancelled


def test_a_cancel_halts_and_names_what_ended_the_run() -> None:
    reason = InterruptReason.SYSTEM
    plan = plan_dispatch(ExecCancelled(output="part\n", reason=reason))

    assert (plan.kind, plan.halted, plan.status) == (
        DispatchKind.CANCELLED,
        True,
        ExecStatus.CANCELLED,
    )
    assert plan.cancelled and not plan.timed_out
    assert plan.cancel_reason is reason


def test_restart_halts_without_a_note() -> None:
    plan = plan_dispatch(ExecLifecycle(output="before\n", kind=ExecLifecycleKind.RESTART))

    assert (plan.kind, plan.halted, plan.status) == (
        DispatchKind.LIFECYCLE,
        True,
        ExecStatus.HALTED,
    )
    assert plan.body == "before\n"
    assert plan.halt_log == "lifecycle AgentRestart"
    assert plan.compact_summary is None


def test_compaction_appends_its_note_and_carries_its_summary_without_halting() -> None:
    plan = plan_dispatch(ExecCompacted(output="work", summary="what matters"))

    assert (plan.kind, plan.halted, plan.status) == (
        DispatchKind.COMPACT,
        False,
        ExecStatus.HALTED,
    )
    assert plan.body == "work\n" + SYSTEM_HALT_NOTE
    assert plan.compact_summary == "what matters"


def test_a_crash_with_output_keeps_the_agent_facing_traceback() -> None:
    result = ExecCrashed(
        output="Traceback (most recent call last):\n  boom\n",
        exc=ExecChildError("ValueError", "boom", None),
        code_reached=True,
    )

    plan = plan_dispatch(result)

    assert (plan.kind, plan.halted, plan.status) == (
        DispatchKind.CRASHED,
        False,
        ExecStatus.FAILED,
    )
    assert plan.body == result.output
    assert not plan.boot_failed


@pytest.mark.parametrize(
    ("code_reached", "verdict", "boot_failed"),
    [
        (False, "the code was NOT executed", True),
        (None, "whether the code executed is unknown", False),
    ],
)
def test_a_crash_without_output_says_what_is_known_about_the_code(
    code_reached: bool | None, verdict: str, boot_failed: bool
) -> None:
    exc = ExecChildError("RuntimeError", "could not read the host bootstrap", "tb")

    plan = plan_dispatch(
        ExecCrashed(output="", exc=exc, full_traceback="tb", code_reached=code_reached)
    )

    assert verdict in plan.body
    assert "RuntimeError: could not read the host bootstrap" in plan.body
    assert "(no output)" not in plan.body
    assert plan.boot_failed is boot_failed
    assert plan.crash is not None and plan.crash.child_traceback == "tb"


def _beat(
    *, now: float = 0.0, deadline: float = 100.0, cancel_requested: bool = False
) -> Stop | None:
    return poll_stop(now=now, deadline=deadline, cancel_requested=cancel_requested)


def test_the_deadline_stops_the_run_only_once_passed() -> None:
    assert _beat(now=100.0, deadline=100.0) is None
    assert _beat(now=100.01, deadline=100.0) is Stop.DEADLINE


def test_cancel_outranks_the_deadline_on_the_same_beat() -> None:
    assert _beat(now=200.0, deadline=100.0, cancel_requested=True) is Stop.CANCEL


def _parent(
    *, cwd: Path, source_root: Path | None, environ: dict[str, str] | None = None
) -> ParentFacts:
    return ParentFacts(
        environ={"VIRTUAL_ENV": "/source/.venv", "PATH": "/bin"} if environ is None else environ,
        cwd=cwd,
        executable="/source/.venv/bin/python",
        source_root=source_root,
        editable_roots=(),
        node="test-node",
        user_home=Path("/home/fixture"),
        host_home=Path("/home/fixture/.meiva/host"),
        meiva_home=Path("/home/fixture/.meiva"),
    )


def _plan(parent: ParentFacts, tmp_path: Path):
    return plan_child_launch(parent, None, tmp_path / "request", tmp_path / "result")


def test_the_child_is_a_fresh_isolated_interpreter_in_the_parents_directory(
    tmp_path: Path,
) -> None:
    launch = _plan(_parent(cwd=tmp_path, source_root=None), tmp_path)

    assert launch.argv == (
        "/source/.venv/bin/python",
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "meiva_harness.agent.execution.child",
    )
    assert launch.cwd == tmp_path


def test_the_child_environment_names_the_envelopes_and_the_agent(tmp_path: Path) -> None:
    parent = _parent(cwd=tmp_path, source_root=None)

    launch = plan_child_launch(
        parent,
        agent_uuid(424242),
        tmp_path / "request",
        tmp_path / "result",
    )

    assert launch.env["MEIVA_AGENT_ID"] == str(agent_uuid(424242))
    assert launch.env["MEIVA_WORKSPACE"] == f"/home/fixture/.meiva/workspaces/{agent_uuid(424242)}"
    assert launch.env["MEIVA_PROCESS_PROFILE"] == "agent"
    assert launch.env["MEIVA_EXEC_REQUEST_FILE"] == str(tmp_path / "request")
    assert launch.env["MEIVA_EXEC_RESULT_FILE"] == str(tmp_path / "result")
    assert launch.env["PATH"] == "/bin"
    assert launch.env["HOME"] == "/home/fixture"
    assert launch.env["MEIVA_NODE_HOME"] == "/home/fixture/.meiva/host"
    assert launch.env["MEIVA_HOME"] == "/home/fixture/.meiva"
    assert launch.env["VIRTUAL_ENV"] == "/source/.venv"
    assert parent.environ == {"VIRTUAL_ENV": "/source/.venv", "PATH": "/bin"}


def test_a_child_outside_its_checkout_drops_the_virtualenv(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    parent = _parent(cwd=outside, source_root=checkout)
    launch = plan_child_launch(parent, None, tmp_path / "request", tmp_path / "result")
    assert "VIRTUAL_ENV" not in launch.env
    inside = _parent(cwd=checkout, source_root=checkout)
    launch_inside = plan_child_launch(inside, None, tmp_path / "request", tmp_path / "result")
    assert launch_inside.env["VIRTUAL_ENV"] == "/source/.venv"
