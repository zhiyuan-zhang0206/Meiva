"""Real-subprocess tests for the process-lifecycle helper owner."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import cast

import psutil
import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.lifecycle import (
    StopOutcome,
    apply_fd_limit,
    apply_spawn_nice,
    run_bounded,
    signal_target,
    spawn,
    spawn_logged,
    stop,
    stop_process,
)
from base.host.env.process_lifecycle import (
    WORKLOAD_NICE,
    ProcessKind,
    SidecarKind,
    StopReason,
    StopTarget,
    spawn_plan,
    stop_plan,
)

_CHILD = Path(__file__).with_name("_lifecycle_child.py")


class _RealTimers:
    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    async def asleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


_TIMERS = _RealTimers()


def _argv(*args: str) -> list[str]:
    return [sys.executable, str(_CHILD), *args]


def _wait_content(path: Path, *, timeout: float = 15.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
        time.sleep(0.02)
    raise AssertionError(f"{path} was never written")


def _wait_pids(path: Path, *, count: int, timeout: float = 15.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            parts = path.read_text(encoding="utf-8").strip().split()
            if len(parts) == count:
                return [int(part) for part in parts]
        time.sleep(0.02)
    raise AssertionError(f"{path} never reported {count} pids")


def _dead(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _wait_dead(pid: int, *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _dead(pid):
            return True
        time.sleep(0.05)
    return False


def _cleanup_process(process: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)


def test_run_bounded_derives_session_ownership_from_the_table() -> None:
    own = run_bounded(
        ProcessKind.EXEC_CHILD,
        _argv("session"),
        timeout_s=30.0,
        text=True,
        capture_output=True,
    )
    own_pid, own_pgrp, own_sid = (int(part) for part in (own.stdout or "").split())
    assert own_pid == own_pgrp == own_sid

    inherited = run_bounded(
        ProcessKind.TOOL,
        _argv("session"),
        timeout_s=30.0,
        text=True,
        capture_output=True,
    )
    child_pid, child_pgrp, child_sid = (int(part) for part in (inherited.stdout or "").split())
    assert child_pgrp == os.getpgrp()
    assert child_sid == os.getsid(0)
    assert child_pid != child_pgrp


def test_run_bounded_refuses_caller_owned_spawn_options() -> None:
    with pytest.raises(ValueError, match="process lifecycle owns"):
        _ = run_bounded(ProcessKind.TOOL, _argv("session"), timeout_s=30.0, start_new_session=True)


def test_run_bounded_rejects_invalid_timeouts_and_unknown_kinds(tmp_path: Path) -> None:
    for bad in (0.0, -1.0, float("inf")):
        with pytest.raises(ValueError, match="timeout_s"):
            _ = run_bounded(ProcessKind.TOOL, _argv("sleep"), timeout_s=bad)
    with pytest.raises(ValueError, match="unknown process kind"):
        _ = run_bounded("bogus", _argv("sleep"), timeout_s=1.0)
    with pytest.raises(ValueError, match="requires an external harness"):
        _ = run_bounded(ProcessKind.EXTERNAL_CLI, _argv("sleep"), timeout_s=1.0)


@pytest.mark.parametrize(
    ("kind", "harness"),
    [
        (ProcessKind.TOOL, None),
        (ProcessKind.EXTERNAL_PROBE, "claude_code"),
    ],
)
def test_run_bounded_timeout_kills_the_whole_tree_and_keeps_partial_output(
    tmp_path: Path,
    kind: ProcessKind,
    harness: str | None,
) -> None:
    pid_file = tmp_path / "tree.pids"
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run_bounded(
            kind,
            _argv("partial_timeout", str(pid_file)),
            timeout_s=1.0,
            harness=harness,
            capture_output=True,
            text=True,
        )
    stdout = cast(str, caught.value.stdout)
    assert "started" in stdout
    parent_pid, grandchild_pid = _wait_pids(pid_file, count=2)
    assert _wait_dead(parent_pid)
    assert _wait_dead(grandchild_pid)


def test_spawn_logged_owns_its_session_and_logs_output(tmp_path: Path) -> None:
    log = tmp_path / "browser" / "child.log"
    proc = spawn_logged(ProcessKind.CHROME, _argv("session"), log, env={})
    try:
        assert proc.wait(timeout=10) == 0
        pid, pgid, sid = (int(value) for value in log.read_text().split())
        assert pid == pgid == sid == proc.pid
    finally:
        _cleanup_process(proc)


def test_stop_gracefully_ends_a_sigterm_honoring_child(tmp_path: Path) -> None:
    signal_file = tmp_path / "signal.txt"
    process = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        _argv("term_grace", str(signal_file)),
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_content(Path(str(signal_file) + ".ready"))
        result = stop(
            ProcessKind.EXEC_CHILD,
            process.pid,
            process=process,
            timers=_TIMERS,
        )
        assert result.outcome is StopOutcome.GRACEFUL
        assert result.returncode == 0
        assert signal_file.read_text(encoding="utf-8").strip() == str(int(signal.SIGTERM))
        assert process.poll() is not None
    finally:
        _cleanup_process(process)


def test_cancel_uses_the_kinds_cancel_signal(tmp_path: Path) -> None:
    signal_file = tmp_path / "signal.txt"
    process = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        _argv("record_signal", str(signal_file)),
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_content(Path(str(signal_file) + ".ready"))
        result = stop(
            ProcessKind.EXEC_CHILD,
            process.pid,
            reason=StopReason.CANCEL,
            process=process,
            timers=_TIMERS,
        )
        assert result.outcome is StopOutcome.GRACEFUL
        assert signal_file.read_text(encoding="utf-8").strip() == str(int(signal.SIGINT))
    finally:
        _cleanup_process(process)


def test_stop_forces_the_group_after_grace_and_reaps_the_child(tmp_path: Path) -> None:
    pid_file = tmp_path / "tree.pids"
    process = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        _argv("ignore_term_spawn", str(pid_file)),
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _parent_pid, grandchild_pid = _wait_pids(pid_file, count=2)
        plan = replace(stop_plan(ProcessKind.EXEC_CHILD), grace_s=0.2, kill_wait_s=3.0)
        result = stop_process(
            process.pid,
            plan=plan,
            timers=_TIMERS,
            process=process,
        )
        assert result.outcome is StopOutcome.FORCED
        assert result.returncode == -int(signal.SIGKILL)
        assert process.poll() == -int(signal.SIGKILL)
        assert _wait_dead(grandchild_pid)

        second = stop_process(
            process.pid,
            plan=plan,
            timers=_TIMERS,
            process=process,
        )
        assert second.outcome is StopOutcome.GRACEFUL
        assert second.returncode == -int(signal.SIGKILL)
    finally:
        _cleanup_process(process)
        if pid_file.exists() and len(pid_file.read_text().split()) == 2:
            grandchild = int(pid_file.read_text().split()[1])
            with contextlib.suppress(psutil.NoSuchProcess):
                psutil.Process(grandchild).kill()


def test_inherited_pid_stop_does_not_signal_sibling_group_members(tmp_path: Path) -> None:
    pids_file = tmp_path / "siblings.pids"
    leader = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        _argv("group_siblings", str(pids_file)),
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        leader_pid, first_pid, second_pid = _wait_pids(pids_file, count=3)
        assert leader_pid == leader.pid
        plan = stop_plan(ProcessKind.BROWSER_COMPANION)
        assert plan.target is StopTarget.PID
        result = stop_process(
            first_pid,
            plan=plan,
            timers=_TIMERS,
        )
        assert result.outcome is StopOutcome.GRACEFUL
        assert _wait_dead(first_pid)
        assert leader.poll() is None
        assert not _dead(second_pid), "sibling in the shared group was signalled"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(leader.pid, signal.SIGKILL)
        _cleanup_process(leader)


def test_stdin_eof_stop_waits_for_the_protocol_request(tmp_path: Path) -> None:
    process = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        _argv("stdin_eof_exit"),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        result = stop(
            ProcessKind.EXTERNAL_CLI,
            process.pid,
            harness="codex",
            process=process,
            timers=_TIMERS,
        )
        assert result.outcome is StopOutcome.GRACEFUL
        assert result.returncode == 0
    finally:
        _cleanup_process(process)


def _read_fd_limit_report(stdout: str) -> dict[str, object]:
    report = object_of(json.loads, stdout)
    assert is_object_dict(report)
    return report


def test_apply_fd_limit_raises_only_for_host_and_pty_sessions() -> None:
    host = subprocess.run(  # noqa: S603 - fixed interpreter and test child script
        _argv("fd_limit", ProcessKind.HOST.value),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert host.returncode == 0, host.stderr
    host_result = _read_fd_limit_report(host.stdout)
    assert host_result["result"] is not None
    assert host_result["soft"] == host_result["result"]

    tool = subprocess.run(  # noqa: S603 - fixed interpreter and test child script
        _argv("fd_limit", ProcessKind.TOOL.value),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert tool.returncode == 0, tool.stderr
    tool_result = _read_fd_limit_report(tool.stdout)
    assert tool_result["result"] is None
    assert tool_result["soft"] == 256

    pty = subprocess.run(  # noqa: S603 - fixed interpreter and test child script
        _argv(
            "fd_limit",
            ProcessKind.SIDECAR.value,
            SidecarKind.PTY_SESSIONS.value,
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert pty.returncode == 0, pty.stderr
    pty_result = _read_fd_limit_report(pty.stdout)
    assert pty_result["result"] == host_result["result"]
    assert apply_fd_limit(ProcessKind.TOOL) is None


def test_signal_target_refuses_an_unknown_target() -> None:
    with pytest.raises(ValueError, match="unknown stop target"):
        _ = signal_target("bogus", os.getpid(), signal.SIGTERM)  # type: ignore[arg-type]


def test_host_one_shot_launchers_use_the_lifecycle_owner() -> None:
    root = Path(__file__).resolve().parents[4]
    scope = (
        (root / "mmhr/domain/birth/harness_cli_login.py").resolve(),
        (root / "mmhr/domain/birth/harness_model_probe.py").resolve(),
        (root / "mmhr/operations/toolchain/git/memory_repo.py").resolve(),
        (
            root / "mmhr/agent_host/invocation/host_runtime/host_db/subscription_balances.py"
        ).resolve(),
        (root / "mmhr/host_deploy/fs_ops.py").resolve(),
        (root / "mmhr/deploy_tools/cli.py").resolve(),
    )
    raw_launch = {"run", "Popen", "check_call", "check_output"}
    for path in scope:
        nodes = ast.walk(ast.parse(path.read_text()))
        direct_calls = [
            node.lineno
            for node in nodes
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
            and node.func.attr in raw_launch
        ]
        assert direct_calls == [], (path.relative_to(root), direct_calls)


def test_run_bounded_lowers_workload_priority_and_preserves_parent() -> None:
    parent_before = os.getpriority(os.PRIO_PROCESS, 0)
    expected = max(parent_before, WORKLOAD_NICE)
    workload = run_bounded(
        ProcessKind.EXEC_CHILD,
        _argv("nice_tree"),
        timeout_s=30.0,
        text=True,
        capture_output=True,
    )
    child_nice, grandchild_nice = (int(part) for part in (workload.stdout or "").split())
    assert child_nice == expected
    assert grandchild_nice == expected
    assert os.getpriority(os.PRIO_PROCESS, 0) == parent_before

    control = run_bounded(
        ProcessKind.TOOL,
        _argv("nice_tree"),
        timeout_s=30.0,
        text=True,
        capture_output=True,
    )
    tool_nice, tool_grandchild_nice = (int(part) for part in (control.stdout or "").split())
    assert tool_nice == parent_before
    assert tool_grandchild_nice == parent_before
    assert os.getpriority(os.PRIO_PROCESS, 0) == parent_before


@pytest.mark.parametrize(
    "kind",
    [ProcessKind.EXEC_CHILD, ProcessKind.SHELL_COMMAND],
)
def test_spawn_lowers_own_session_and_own_group_workload_trees(kind: ProcessKind) -> None:
    parent_before = os.getpriority(os.PRIO_PROCESS, 0)
    expected = max(parent_before, WORKLOAD_NICE)
    proc = spawn(kind, _argv("nice_tree"), env={}, stdout=subprocess.PIPE)
    try:
        output, _ = proc.communicate(timeout=10)
        child_nice, grandchild_nice = (int(part) for part in output.decode().split())
        assert child_nice == expected
        assert grandchild_nice == expected
        assert os.getpriority(os.PRIO_PROCESS, 0) == parent_before
    finally:
        _cleanup_process(proc)


def test_apply_spawn_nice_uses_process_priority_for_inherited_group() -> None:
    parent_before = os.getpriority(os.PRIO_PROCESS, 0)
    parent_pgid = os.getpgrp()
    expected = max(parent_before, WORKLOAD_NICE)
    proc = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        _argv("nice_tree", "wait"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        ready = object_of(proc.stdout.readline)
        assert isinstance(ready, bytes) and ready.strip() == b"ready"
        assert os.getpgid(proc.pid) == parent_pgid
        plan = spawn_plan(ProcessKind.EXTERNAL_CLI, harness="codex")
        applied = apply_spawn_nice(proc.pid, plan)
        assert applied == expected
        assert os.getpriority(os.PRIO_PROCESS, proc.pid) == expected
        assert os.getpriority(os.PRIO_PROCESS, 0) == parent_before
        assert os.getpriority(os.PRIO_PGRP, parent_pgid) == parent_before
        _ = proc.stdin.write(b"\n")
        proc.stdin.flush()
        nice_line = object_of(proc.stdout.readline)
        assert isinstance(nice_line, bytes)
        child_nice, grandchild_nice = (int(part) for part in nice_line.split())
        assert child_nice == expected
        assert grandchild_nice == expected
        assert proc.wait(timeout=10) == 0
    finally:
        _cleanup_process(proc)


def test_apply_spawn_nice_refuses_prio_pgrp_when_child_shares_parent_pgid() -> None:
    calls: list[tuple[str, int, int, int | None]] = []

    def fake_getpriority(which: int, who: int) -> int:
        calls.append(("get", which, who, None))
        return 0

    def fake_setpriority(which: int, who: int, priority: int) -> None:
        calls.append(("set", which, who, priority))

    plan = spawn_plan(ProcessKind.EXEC_CHILD)
    assert plan.start_new_session is True
    assert (
        apply_spawn_nice(
            4242,
            plan,
            getpriority=fake_getpriority,
            setpriority=fake_setpriority,
            getpgid=lambda _pid: 1000,
            getpgrp=lambda: 1000,
        )
        == WORKLOAD_NICE
    )
    assert calls == [
        ("get", os.PRIO_PROCESS, 4242, None),
        ("set", os.PRIO_PROCESS, 4242, WORKLOAD_NICE),
    ]


def test_apply_spawn_nice_degrades_cleanly_on_exit_permission_and_os_errors() -> None:
    plan = spawn_plan(ProcessKind.EXEC_CHILD)
    done = subprocess.Popen(_argv("exit_now"))  # noqa: S603 - fixed interpreter and test child script
    assert done.wait(timeout=10) == 0
    assert apply_spawn_nice(done.pid, plan) is None

    def raise_permission(_which: int, _who: int, _priority: int) -> None:
        raise PermissionError("denied")

    def raise_os_error(_which: int, _who: int, _priority: int) -> None:
        raise OSError("unexpected")

    assert (
        apply_spawn_nice(
            4242,
            plan,
            getpriority=lambda _which, _who: 0,
            setpriority=raise_permission,
            getpgid=lambda pid: pid,
            getpgrp=lambda: 1000,
        )
        is None
    )
    assert (
        apply_spawn_nice(
            4242,
            plan,
            getpriority=lambda _which, _who: 0,
            setpriority=raise_os_error,
            getpgid=lambda pid: pid,
            getpgrp=lambda: 1000,
        )
        is None
    )
    assert (
        apply_spawn_nice(
            4242,
            plan,
            getpriority=lambda _which, _who: 15,
            setpriority=raise_permission,
            getpgid=lambda pid: pid,
            getpgrp=lambda: 1000,
        )
        == 15
    )
