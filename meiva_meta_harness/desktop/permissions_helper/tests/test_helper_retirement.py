from __future__ import annotations

import json
import signal
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.desktop.permissions_helper import launchd_job as jobs
from meiva_meta_harness.desktop.permissions_helper import lifecycle
from meiva_meta_harness.desktop.permissions_helper.tests.support import (
    helper_build_env,
    launchctl_reply,
    launchd_facts,
)
from meiva_meta_harness.desktop.permissions_helper.tests.test_permissions_helper import (
    fake_identity_reply,
    stage_signing_identity,
)

# meiva:note
# The subject of this module is the launchd helper's retirement: launchd, launchctl replies and
# the helper's plist exist on the named host and nowhere else. Declaring it once at module level
# keeps every case on the `host-marks` lane that runs it there, and turns the other hosts into a
# skip with one reason instead of ten failures that look like regressions.
pytestmark = pytest.mark.requires_host("darwin")


def _absent_job(cmd: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(list(cmd), 113, b"", b"Could not find service")


# meiva:note
# The replacement guard over a home whose launchd job is absent: the processes that run the
# executable are the real ones.
class _RetirementGuard:
    def __init__(self, home: Path) -> None:
        self._home = home

    def require(self, executable: Path) -> None:
        jobs.require_retired_helper(
            executable,
            home=self._home,
            facts=launchd_facts(self._home),
            run=_absent_job,
        )


def test_isolated_helper_build_never_replaces_installed_artifact(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    installed = home / "helper"
    installed.mkdir(parents=True)
    sentinel = installed / "build-state.json"
    sentinel.write_text("unchanged installed state")
    candidate = tmp_path / "candidate"
    stage_signing_identity(installed)

    commands: list[list[str]] = []

    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        argv = list(command)
        if (identity := fake_identity_reply(argv, app_dir=installed)) is not None:
            return identity
        commands.append(argv)
        if argv[0] == "swiftc":
            Path(argv[-1]).write_bytes(b"test executable")
        if argv[:3] == ["codesign", "-d", "-r-"]:
            return subprocess.CompletedProcess(argv, 0, b"designated => adhoc-dr\n", b"")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    env = helper_build_env(home, run)
    app, rebuilt = lifecycle.build_and_sign(destination=candidate, env=env)
    assert rebuilt and app == candidate / "MeivaPermissionsHelper.app"
    assert sentinel.read_text() == "unchanged installed state"
    assert sorted(path.name for path in installed.iterdir()) == [
        "build-state.json",
        "signing.keychain-db",
        "signing.keychain-pass",
    ]
    assert (candidate / "build-state.json").is_file()
    assert [Path(command[0]).name for command in commands] == ["swiftc", "codesign", "codesign"]


# meiva:note
# The account's own production helper directory is protected from an isolated build by the user
# home the facts carry, not by whichever home this process happens to run under.
def test_the_helper_directory_of_the_account_is_protected_from_isolated_builds(
    tmp_path: Path,
) -> None:
    user_home = tmp_path / "user"
    app_dir = tmp_path / "home" / "helper"

    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="outside the installed"):
        lifecycle.build_directory(
            user_home / ".meiva" / "helper", app_dir=app_dir, user_home=user_home
        )
    other = tmp_path / "somebody" / ".meiva" / "helper"
    assert lifecycle.build_directory(other, app_dir=app_dir, user_home=user_home) == other


# meiva:note
# A stale helper installed under `<tmp>/home`, with launchd answering `loaded` for its job. Every
# tool call goes through one runner, which records the order of the steps in `events`.
def _stale_installed_helper(
    tmp_path: Path,
    events: list[str],
    *,
    dr: str = "adhoc-dr-new",
    loaded: bool = False,
) -> tuple[Path, lifecycle.BuildEnv]:
    home = tmp_path / "home"
    installed = home / "helper"
    exe = installed / "MeivaPermissionsHelper.app" / "Contents" / "MacOS" / "MeivaPermissionsHelper"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"old helper")
    state = {"source_hash": "old", "dr": dr, "signed_at": "2026-09-29T00:00:00+00:00"}
    (installed / "build-state.json").write_text(json.dumps(state))
    stage_signing_identity(installed)

    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        argv = list(command)
        if (job := launchctl_reply(argv, loaded=loaded)) is not None:
            events.append("launchd")
            return job
        if (identity := fake_identity_reply(argv, app_dir=installed)) is not None:
            return identity
        if argv[:3] == ["codesign", "-d", "-r-"]:
            events.append("read-dr")
            return subprocess.CompletedProcess(argv, 0, b"designated => adhoc-dr-new\n", b"")
        if argv[:2] == ["codesign", "--verify"]:
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        events.append(Path(argv[0]).name)
        if argv[0] == "swiftc":
            assert exe.read_bytes() == b"old helper", "the compile must precede removal"
            Path(argv[-1]).write_bytes(b"new helper")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    return exe, helper_build_env(home, run)


@pytest.mark.parametrize("blocker", ["loaded", "plist", "pid"])
def test_stale_installed_helper_is_never_replaced_while_in_use(
    tmp_path: Path, blocker: str
) -> None:
    events: list[str] = []
    exe, env = _stale_installed_helper(tmp_path, events, loaded=blocker == "loaded")
    state = (exe.parents[3] / "build-state.json").read_text()
    if blocker == "plist":
        jobs.helper_job_plist_path(env.home, facts=env.facts).parent.mkdir(parents=True)
        jobs.helper_job_plist_path(env.home, facts=env.facts).write_bytes(b"retained definition")
    if blocker == "pid":
        # meiva:note
        # A live process runs the installed executable: this test process, through a link.
        exe.unlink()
        exe.symlink_to(Path(sys.executable).resolve())
    reason = {
        "loaded": "launchd still has",
        "plist": "still registered",
        "pid": r"pid \d+(, \d+)* still runs",
    }
    with pytest.raises(RuntimeError, match=reason[blocker]) as refused:
        lifecycle.build_and_sign(destination=None, env=env)
    assert "stop and unregister" in str(refused.value)
    if blocker != "pid":
        assert exe.read_bytes() == b"old helper"
    assert (exe.parents[3] / "build-state.json").read_text() == state
    assert not {"swiftc", "codesign"} & set(events)


@pytest.mark.parametrize("previous_dr", ["adhoc-dr-new", "adhoc-dr-old"])
def test_retired_stale_installed_helper_is_replaced_after_the_compile(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    previous_dr: str,
) -> None:
    events: list[str] = []
    exe, env = _stale_installed_helper(tmp_path, events, dr=previous_dr)

    assert lifecycle.build_and_sign(destination=None, env=env) == (exe.parents[2], True)
    assert exe.read_bytes() == b"new helper"
    assert " ".join(events) == "launchd swiftc launchd codesign read-dr"
    state = object_of(json.loads, (exe.parents[3] / "build-state.json").read_text())
    assert is_object_dict(state)
    assert state["dr"] == "adhoc-dr-new"
    assert state["source_hash"] == lifecycle.source_content_hash(env.sources)
    warned = "need granting again" in capsys.readouterr().err
    assert warned == (previous_dr != "adhoc-dr-new")


def test_stale_installed_helper_survives_a_host_that_cannot_compile(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    exe, env = _stale_installed_helper(tmp_path, events)
    state = (exe.parents[3] / "build-state.json").read_text()

    def fail(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        argv = list(command)
        if (job := launchctl_reply(argv, loaded=False)) is not None:
            return job
        if (identity := fake_identity_reply(argv, app_dir=env.app_dir)) is not None:
            return identity
        if argv[0] == "swiftc":
            return subprocess.CompletedProcess(argv, 1, b"", b"swiftc failed")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="swiftc failed"):
        lifecycle.build_and_sign(destination=None, env=replace(env, run=fail))
    assert exe.read_bytes() == b"old helper"
    assert (exe.parents[3] / "build-state.json").read_text() == state
    assert "codesign" not in events


def test_isolated_artifact_stays_immutable_without_consulting_the_home_job(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    _, env = _stale_installed_helper(tmp_path, events)
    candidate = tmp_path / "candidate"
    exe = candidate / "MeivaPermissionsHelper.app" / "Contents" / "MacOS" / "MeivaPermissionsHelper"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"prepared helper")

    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="immutable"):
        lifecycle.build_and_sign(destination=candidate, env=env)
    assert exe.read_bytes() == b"prepared helper"
    assert events == []


def test_replacement_guard_names_a_live_process_running_the_artifact(
    tmp_path: Path,
) -> None:
    guard = _RetirementGuard(tmp_path)
    guard.require(tmp_path / "unused-executable")
    child = subprocess.Popen(
        [sys.executable, "-m", "meiva_meta_harness.desktop.permissions_helper.tests.support"]
    )
    try:
        with pytest.raises(RuntimeError, match=rf"pid (\d+, )*{child.pid}\b.* still runs"):
            guard.require(Path(sys.executable))
    finally:
        child.kill()
        child.wait(timeout=5)


@pytest.mark.parametrize("linked_directory", [False, True])
def test_retirement_signals_only_the_job_pid_even_with_two_matching_images(
    tmp_path: Path, linked_directory: bool
) -> None:
    # Exercise Darwin's real process image lookup with two test-owned sleepers.
    # The second is not launchd's job and must still block replacement.
    exe = Path("/bin/sleep").resolve()
    if linked_directory:
        # Model a directory alias such as /bin -> /usr/bin on Linux.
        link = tmp_path / "bin"
        link.symlink_to(exe.parent, target_is_directory=True)
        exe = link / exe.name
    owned = subprocess.Popen([str(exe), "30"])
    stray = subprocess.Popen([str(exe), "30"])

    def query(cmd: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(list(cmd), 0, f"\tpid = {owned.pid}\n".encode(), b"")

    try:
        env = helper_build_env(tmp_path, query)
        job = jobs.inspect_helper_job(tmp_path, facts=env.facts, run=query)
        assert job is not None and job.pid == owned.pid
        assert {owned.pid, stray.pid} <= set(jobs.executable_pids(exe))
        with pytest.raises(RuntimeError, match=f"still running.*{stray.pid}"):
            jobs.wait_for_helper_exit(
                exe,
                app_dir=exe.parent,
                timers=env.timers,
                job=job,
                pids_for=lambda _: [p.pid for p in (owned, stray) if p.poll() is None],
            )
        assert owned.wait(timeout=5) == -signal.SIGTERM
        assert stray.poll() is None
    finally:
        for child in (owned, stray):
            if child.poll() is None:
                child.kill()
            _ = child.wait(timeout=5)
