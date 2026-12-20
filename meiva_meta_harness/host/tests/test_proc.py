"""base.host.proc — the liveness probe and `run_bounded`'s tree-bounded timeout.

The `run_bounded` cases spawn REAL process trees (parent + grandchild), because
the defect being fixed lives entirely in who survives a kill: a mocked
subprocess cannot leak a descendant.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import psutil
import pytest

from base.host.atomic_io import SYSTEM_FS, AtomicWriter, Fs
from base.host.proc import (
    ProcessObservation,
    child_state,
    kill_process_tree,
    process_alive,
    read_process,
    run_bounded,
    terminate_owned_tree,
)
from base.host.proc import (
    timeout_stderr_tail as proc_timeout_stderr_tail,
)
from base.native_process.ownership import OwnedProcess, capture_tree
from meiva_meta_harness.host.tests._hosting_child import report_pid


def test_own_pid_is_alive() -> None:
    """This very process is, by definition, alive."""
    assert process_alive(os.getpid()) is True


def test_unused_pid_is_dead() -> None:
    """A pid that names no process reads as dead (ProcessLookupError)."""
    # Very high pid that is essentially never allocated; if it somehow is, the
    # probe still returns a bool — the assertion below just checks the typical
    # "no such process" path.
    assert process_alive(2_000_000_000) is False


# --- hosting_exec_domain -------------------------------------
#
# The predicate reads the SESSION LEADER's argv, so the join/follow cases run as
# spawned children with `start_new_session` — their own session, the shape the
# exec runtime creates for every exec domain. A same-process call cannot join a
# synthetic session, and the suite's ambient session must not decide these.

_HOSTING_CHILD = Path(__file__).with_name("_hosting_child.py")


def _predicate_in_new_session(*argv_tail: str) -> str:
    result = subprocess.run(  # noqa: S603 — fixed interpreter + test child script, fixture argv
        [sys.executable, str(_HOSTING_CHILD), "predicate", *argv_tail],
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


# meiva:note
# The exec spawn makes its root the session leader; the entry module on its
# argv is what marks the session as an exec domain.
def test_hosting_exec_domain_names_the_entry_of_its_session_leader() -> None:
    entry = "meiva_harness.agent.execution.child"
    assert _predicate_in_new_session(entry) == repr(entry)


def test_hosting_exec_domain_none_when_the_leader_is_not_an_exec_entry() -> None:
    """A session whose leader is anything else — the per-session PTY host shape
    behind `meiva.shell.run_background` (a login shell) — is not an exec domain."""
    assert _predicate_in_new_session() == "None"


def test_hosting_exec_domain_follows_the_session_through_a_broken_parent_chain(
    tmp_path: Path,
) -> None:
    """The incident shape: `sh -c "nohup … &"` reparents the child out
    of every covered lineage (the ancestry guard's blind spot) but cannot leave
    the session — membership still reads the exec domain, and the group that
    dies with the call with it."""
    out = tmp_path / "reparented.txt"
    leader = subprocess.Popen(  # noqa: S603 — fixed interpreter + test child script, fixture argv
        [
            sys.executable,
            str(_HOSTING_CHILD),
            "reparent",
            str(out),
            "meiva_harness.agent.execution.child",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert leader.stdout is not None
        leader_pid = int(leader.stdout.readline().strip())
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if out.exists() and len(out.read_text().split()) >= 3:
                break
            time.sleep(0.05)
        assert out.exists(), "the reparented child never wrote its predicate result"
        entry, sid, leader_was_an_ancestor = out.read_text().splitlines()[-1].split()
        # The reading was taken while the leader (the synthetic exec root) was
        # alive — what a call's exec domain looks like mid-call.
        assert leader.poll() is None
        assert entry == "meiva_harness.agent.execution.child"
        assert int(sid) == leader_pid  # still inside the exec session
        assert leader_was_an_ancestor == "False"  # and no longer under its lineage
    finally:
        leader.kill()
        leader.wait(timeout=30)


# --- run_bounded fixtures -------------------------------------------------
#
# The fixture reproduces a launcher shape: the
# process Python spawns is a *launcher* that starts the real work and then goes
# to sleep. Killing only the top process leaves the work running.

_PARENT_SCENARIO = "parent_long"

# A parent whose grandchild exits on its own and is never reaped: the grandchild
# is a zombie child by the time the timeout enumerates the tree, which is the
# "descendant went away before the kill" case in its deterministic form.
_PARENT_SHORTLIVED_CHILD_SCENARIO = "parent_short"

_TIMEOUT_S = 3.0


def _fixture(tmp_path: Path, scenario: str) -> tuple[list[str], Path]:
    """Write a parent script; return its argv and the path it reports its
    grandchild's pid to."""
    pid_file = tmp_path / "grandchild.pid"
    return [sys.executable, str(_HOSTING_CHILD), scenario, str(pid_file)], pid_file


def _grandchild_pid(pid_file: Path) -> int:
    """The grandchild pid the fixture recorded before it went to sleep. Written
    within milliseconds of launch, so a timeout of seconds always sees it."""
    assert pid_file.exists(), "fixture never reported its grandchild pid"
    return int(pid_file.read_text())


# meiva:note
# The 8152 flake: the tests poll `pid_file.exists()` and then `int()` its content, and a reader
# landing between "the file exists" and "its content is there" is timing-dependent. So this stops
# the writer at that instant instead: when the content is fully written but not yet published
# (the rename), the pid file must not exist at all. A writer that truncates the final path first
# (`Path.write_text`) never reaches the rename and fails here.
def test_report_pid_never_exposes_a_partial_pid_file(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    at_publish: list[bool] = []

    def replace(source: Path, target: Path) -> None:
        assert target == pid_file
        assert source.read_text() == "4242", "content must be complete before it is published"
        at_publish.append(pid_file.exists())
        SYSTEM_FS.replace(source, target)

    writer = AtomicWriter(Fs(replace=replace, fsync=SYSTEM_FS.fsync, fchmod=SYSTEM_FS.fchmod))
    report_pid(pid_file, 4242, writer=writer)

    assert at_publish == [False], "pid file visible before its content was complete"
    assert pid_file.read_text() == "4242"


def _dead(pid: int) -> bool:
    """Whether `pid` is gone. A zombie counts as dead: a killed grandchild whose
    parent we also killed is unreaped for the instant before init collects it."""
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _dead(pid):
            return True
        time.sleep(0.05)
    return False


# --- the delta this PR ships ---------------------------------------------


def test_plain_subprocess_run_leaks_the_grandchild(tmp_path: Path) -> None:
    """The pre-fix behaviour, asserted rather than assumed: `subprocess.run`'s
    timeout kills the process it spawned and the grandchild survives.

    This is the leak. If a future CPython ever tree-kills, this test fails — and
    that failure is the news, not a break.
    """
    argv, pid_file = _fixture(tmp_path, _PARENT_SCENARIO)
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(argv, timeout=_TIMEOUT_S, check=False)  # noqa: S603 — fixture argv
    gpid = _grandchild_pid(pid_file)
    try:
        assert not _dead(gpid), "expected the stdlib timeout to leave the grandchild alive"
    finally:
        kill_process_tree(gpid)


def test_run_bounded_kills_the_whole_tree(tmp_path: Path) -> None:
    """`run_bounded` on the same fixture: parent AND grandchild are gone, and
    `TimeoutExpired` still propagates so a caller that treats a timeout as a
    fetch failure is unaffected."""
    argv, pid_file = _fixture(tmp_path, _PARENT_SCENARIO)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run_bounded(argv, timeout=_TIMEOUT_S, capture_output=True, text=True)
    gpid = _grandchild_pid(pid_file)
    try:
        assert _wait_dead(gpid), "the grandchild outlived the bound"
        assert caught.value.timeout == _TIMEOUT_S
    finally:
        kill_process_tree(gpid)  # no-op when the bound did its job


def test_run_bounded_tolerates_a_descendant_that_already_exited(tmp_path: Path) -> None:
    """A descendant gone before the kill is normal, not an error: the timeout
    still surfaces as `TimeoutExpired` and the tree still ends up dead."""
    argv, pid_file = _fixture(tmp_path, _PARENT_SHORTLIVED_CHILD_SCENARIO)
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded(argv, timeout=_TIMEOUT_S, capture_output=True, text=True)
    assert _wait_dead(_grandchild_pid(pid_file))


def test_kill_process_tree_on_an_absent_pid_is_a_noop() -> None:
    """Killing a pid that is already gone must not raise — every caller reaches
    this racing the process's own exit."""
    kill_process_tree(2_000_000_000)


def test_unreadable_tree_cannot_report_completed_cleanup() -> None:
    def unreadable(_parent: OwnedProcess) -> set[OwnedProcess]:
        raise psutil.AccessDenied(5252)

    # It is safe to name this test process: the failure must precede any signal.
    with pytest.raises(psutil.AccessDenied):
        kill_process_tree(os.getpid(), tree_capture=unreadable)


def test_kill_process_tree_skips_stale_ancestry(tmp_path: Path) -> None:
    """A stale children() map must not authorize signalling an unrelated PID."""
    argv, pid_file = _fixture(tmp_path, _PARENT_SCENARIO)
    with (
        subprocess.Popen(argv) as parent,  # noqa: S603 - test-owned interpreter and script
        subprocess.Popen(
            [sys.executable, "meiva_meta_harness/host/tests/_hosting_child.py", "sleep"]
        ) as unrelated,
    ):
        try:
            deadline = time.monotonic() + 30
            while not pid_file.exists():
                assert time.monotonic() < deadline, "fixture did not start"
                time.sleep(0.01)
            grandchild_pid = _grandchild_pid(pid_file)
            parent_proc = psutil.Process(parent.pid)
            parent_owner = OwnedProcess.capture(parent_proc)
            candidates = [*parent_proc.children(recursive=True), psutil.Process(unrelated.pid)]
            captured = capture_tree(parent_owner, candidate_children=candidates)
            members = [*(captured - {parent_owner}), parent_owner]
            terminate_owned_tree(members, grace_s=0.1)
            assert _dead(parent.pid)
            assert _wait_dead(grandchild_pid), "real descendant survived cleanup"
            assert unrelated.poll() is None, "stale ancestry authorized an unrelated process signal"
        finally:
            parent.kill()
            unrelated.kill()
            if pid_file.exists():
                kill_process_tree(_grandchild_pid(pid_file), grace_s=0.1)


# meiva:note
# A PID with different birth evidence is spared at either signal boundary;
# Popen spawns the test-owned _hosting_child.py helper script.
@pytest.mark.parametrize("changed_before", ["terminate", "kill"])
def test_kill_process_tree_skips_changed_identity(tmp_path: Path, changed_before: str) -> None:
    ready, terminated = tmp_path / "ready", tmp_path / "term"
    child = subprocess.Popen(  # noqa: S603
        [sys.executable, "-I", str(_HOSTING_CHILD), "ignore_term", str(ready), str(terminated)]
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        real = OwnedProcess.capture(psutil.Process(child.pid))
        stale = OwnedProcess(
            real.pid,
            real.birth + 1.0,
            None if real.starttime is None else real.starttime + 1,
        )
        if changed_before == "terminate":
            terminate_owned_tree([stale], grace_s=0.05)
            assert not terminated.exists()
            assert child.poll() is None
        else:
            real.send_signal(signal.SIGTERM)
            deadline = time.monotonic() + 30
            while not terminated.exists():
                assert time.monotonic() < deadline
                time.sleep(0.01)
            terminate_owned_tree([stale], grace_s=0.05)
            assert terminated.exists()
            assert child.poll() is None
    finally:
        child.kill()
        child.wait(timeout=5)


# meiva:note
# The captured process ignores TERM; changing its wall reading cannot spare it. The exit status is
# the stage evidence: a child that ignores TERM can only come out of the escalation as `-SIGKILL`,
# so the judgement needs no file the child has to be scheduled to write inside the grace.
# Popen spawns the test-owned _hosting_child.py helper script.
def test_tree_escalation_survives_birth_wall_clock_step(tmp_path: Path) -> None:
    ready, terminated = tmp_path / "ready", tmp_path / "term"
    child = subprocess.Popen(  # noqa: S603
        [sys.executable, "-I", str(_HOSTING_CHILD), "ignore_term", str(ready), str(terminated)]
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        real = OwnedProcess.capture(psutil.Process(child.pid))
        drifted = (
            OwnedProcess(real.pid, real.birth - 3600.0, real.starttime)
            if real.starttime is not None
            else real
        )
        terminate_owned_tree([drifted], grace_s=0.2)
        assert _dead(child.pid), "clock drift spared the exact captured process at escalation"
        assert child.wait(timeout=10) == -signal.SIGKILL, (
            "the kill stage, not the TERM stage, ended it"
        )
    finally:
        child.kill()
        child.wait(timeout=5)


# --- the subprocess.run-shaped surface -----------------------------------


def test_run_bounded_returns_a_completed_process() -> None:
    """The happy path is `subprocess.run`'s: returncode + captured output, and no
    exception on a non-zero exit."""
    result = run_bounded(
        [sys.executable, str(_HOSTING_CHILD), "exit_with", "out", "3"],
        timeout=30.0,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3
    assert result.stdout.strip() == "out"


# meiva:note
# `function(*args, **kwargs)` with the call unchecked: the test hands `run_bounded` an argument its signature
# refuses on purpose, to see the runtime refuse it too.
def _called_untyped(function: Callable[..., object], *args: object, **kwargs: object) -> object:
    return function(*args, **kwargs)


def test_run_bounded_rejects_check() -> None:
    """There is deliberately no `check=`; a caller assuming run's semantics gets
    a TypeError rather than a silently ignored kwarg."""
    with pytest.raises(TypeError):
        _called_untyped(
            run_bounded, [sys.executable, str(_HOSTING_CHILD), "noop"], timeout=30.0, check=True
        )


def test_run_bounded_rejects_capture_output_with_explicit_pipes() -> None:
    """`capture_output` must not silently overwrite a caller's own stdout."""
    with pytest.raises(ValueError, match="capture_output"):
        run_bounded(
            [sys.executable, str(_HOSTING_CHILD), "noop"],
            timeout=30.0,
            capture_output=True,
            stdout=subprocess.DEVNULL,
        )


# --- timeout_stderr_tail: the timeout-point evidence ----------------------


def test_timeout_stderr_tail_returns_the_last_lines_as_text() -> None:
    """The partial stderr a `run_bounded` timeout carries (drained after the
    tree kill) is normalized to the last non-empty lines, joined — the timeout
    point a caller logs or returns."""
    exc = subprocess.TimeoutExpired(
        cmd=["git", "fetch"],
        timeout=30.0,
        stderr="ssh: connect to host github.com port 22: Connection timed out\n",
    )
    assert proc_timeout_stderr_tail(exc) == (
        "ssh: connect to host github.com port 22: Connection timed out"
    )


def test_timeout_stderr_tail_normalizes_bytes_and_none() -> None:
    """`TimeoutExpired.stderr` is typed `str | bytes | None`; bytes decode and
    None (a child killed before it wrote anything) yields an empty string —
    itself the evidence that the hang was pre-output, not mid-transfer."""
    exc = subprocess.TimeoutExpired(
        cmd=["git", "fetch"], timeout=30.0, stderr=b"Receiving objects: 45% (123/271)\r"
    )
    assert proc_timeout_stderr_tail(exc) == "Receiving objects: 45% (123/271)"

    exc = subprocess.TimeoutExpired(cmd=["git", "fetch"], timeout=30.0, stderr=None)
    assert proc_timeout_stderr_tail(exc) == ""


def test_timeout_stderr_tail_bounds_the_number_of_lines() -> None:
    exc = subprocess.TimeoutExpired(cmd=["git", "fetch"], timeout=30.0, stderr="a\nb\nc\nd\n")
    assert proc_timeout_stderr_tail(exc) == "b | c | d"
    assert proc_timeout_stderr_tail(exc, lines=2) == "c | d"


# --- the git-driving modules stay converted ------------------------------


# The modules that drive git on Meiva's behalf — the ones whose timeouts were
# silently bounding only a launcher. A `subprocess.run(timeout=)`
# reappearing in any of them is the regression, and it is invisible on review
# because it looks exactly like a correct bound.


# -- child_state: the tree self-check's chain probe ----------------------------


def test_child_state_attached_for_a_live_child() -> None:
    proc = subprocess.Popen(
        [sys.executable, "meiva_meta_harness/host/tests/_hosting_child.py", "sleep"]
    )
    try:
        assert child_state(proc.pid, os.getpid(), read=read_process) == "attached"
    finally:
        proc.kill()
        proc.wait()


def test_child_state_detached_for_a_live_non_child() -> None:
    proc = subprocess.Popen(
        [sys.executable, "meiva_meta_harness/host/tests/_hosting_child.py", "sleep"]
    )
    try:
        # The child's parent is THIS process, never this process's own parent.
        assert child_state(proc.pid, os.getppid(), read=read_process) == "detached"
    finally:
        proc.kill()
        proc.wait()


def test_child_state_missing_for_a_reaped_pid() -> None:
    proc = subprocess.Popen(
        [sys.executable, "meiva_meta_harness/host/tests/_hosting_child.py", "noop"]
    )
    proc.wait()
    assert child_state(proc.pid, os.getpid(), read=read_process) == "missing"


def test_child_state_missing_for_a_zombie() -> None:
    proc = subprocess.Popen(
        [sys.executable, "meiva_meta_harness/host/tests/_hosting_child.py", "sleep"]
    )
    proc.kill()
    handle = psutil.Process(proc.pid)
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and handle.status() != psutil.STATUS_ZOMBIE:
        time.sleep(0.01)
    try:
        assert handle.status() == psutil.STATUS_ZOMBIE, "child never became a zombie"
        assert child_state(proc.pid, os.getpid(), read=read_process) == "missing"
    finally:
        proc.wait()


def test_child_state_unverifiable_when_the_read_fails() -> None:
    # meiva:note
    # The fault is injected rather than made: `AccessDenied` comes from a process
    # another user owns, which a suite that starts its own children cannot arrange.
    def refuses(pid: int) -> ProcessObservation:
        raise psutil.AccessDenied

    assert child_state(999999, os.getpid(), read=refuses) == "unverifiable"
