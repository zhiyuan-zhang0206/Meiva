from __future__ import annotations

import asyncio
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import psutil
import pytest

from agent.execution.tests.launch import EXEC_TEST_SETTINGS
from agent.graph.exec._exec_host import RunIds, run_on_exec_host
from agent.graph.exec._result import ExecCrashed, ExecDone
from agent.graph.exec.tests.exec_host import live_exec_host
from agent.graph.exec.tests.process_inputs import real_parent
from base.config.tests.configuration import defaults, fixture_slices
from base.native_process.exec_domain import ExecProcessDomain
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.native_process.tests.fake_process_control import FakeProcessControl
from base.paths import exec_run_dir
from base.sessions.posixproc import process_group_has_live_members
from meiva.tests.fixtures.pin_agent import exec_context

_AGENT_ID = 424242

_GROUP_CHILD = Path(__file__).parent / "resources" / "group_child.py"
_IDS = RunIds(UUID(int=3), UUID(int=1), UUID(int=2))


async def _wait_for(path: Path, timeout_s: float = 10.0) -> str:
    deadline = time.monotonic() + timeout_s
    while not path.exists() or not path.read_text():
        assert time.monotonic() < deadline, f"{path} was never written"
        await asyncio.sleep(0.02)
    return path.read_text()


async def _assert_gone(pid: int, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return
        except psutil.NoSuchProcess:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"process {pid} is still alive")


async def test_kill_and_reap_ends_the_whole_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "member.pid"
    proc, domain = ExecProcessDomain.launch_posix(
        [sys.executable, "-I", str(_GROUP_CHILD), str(pid_file)],
        process_control=SYSTEM_PROCESS_CONTROL,
    )
    member = int(await _wait_for(pid_file))

    assert domain.kill_and_reap() == -signal.SIGKILL

    await _assert_gone(member)
    assert not process_group_has_live_members(proc.pid)


def test_a_reaped_leader_is_never_signalled() -> None:
    process_control = FakeProcessControl(forward_to=SYSTEM_PROCESS_CONTROL)
    proc, domain = ExecProcessDomain.launch_posix(["true"], process_control=process_control)
    assert proc.wait(timeout=10) == 0

    domain.signal(signal.SIGKILL)

    assert domain.kill_and_reap() == 0
    assert process_control.signals == []


def test_launch_owns_process_grouping() -> None:
    with pytest.raises(ValueError, match="process grouping"):
        ExecProcessDomain.launch_posix(
            ["true"],
            process_control=SYSTEM_PROCESS_CONTROL,
            start_new_session=False,
        )


async def test_a_run_ends_with_its_group_dead_and_its_files_removed(tmp_path: Path) -> None:
    pid_file = tmp_path / "member.pid"
    code = (
        "import pathlib, subprocess, sys\n"
        "member = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(member.pid))\n"
        "print('leader done')\n"
    )

    async with live_exec_host() as host:
        result, payload = await run_on_exec_host(
            code,
            exec_context(_AGENT_ID),
            asyncio.Event(),
            30.0,
            exec_dir=tmp_path / "exec",
            parent=real_parent(),
            runner=host.link,
            accumulation_max_chars=1_000_000,
            ids=_IDS,
            settings=EXEC_TEST_SETTINGS,
        )

    assert isinstance(result, ExecDone), result.output
    assert payload is not None and payload.kind == "done"
    await _assert_gone(int(pid_file.read_text()))
    assert not list((tmp_path / "exec" / str(_AGENT_ID)).iterdir())


# meiva:note
# The context's home, a directory apart from the environment's, decides where a run keeps its
# request and result files: the adapter builds the run directory from `context.meiva_home`.
async def test_a_run_keeps_its_files_under_the_contexts_home(tmp_path: Path) -> None:
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    context = replace(
        exec_context(_AGENT_ID),
        meiva_home=other_home,
        agent=fixture_slices(default_reader=defaults()),
    )
    async with live_exec_host() as host:
        result, _payload = await host.process(real_parent()).run(
            "print('ran')",
            context,
            asyncio.Event(),
            state={},
            settings=EXEC_TEST_SETTINGS,
        )

    assert isinstance(result, ExecDone), result.output
    assert (exec_run_dir(other_home) / str(_AGENT_ID)).is_dir()


async def test_a_detached_output_holder_cannot_hold_the_run_past_the_drain_bound(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "detached.pid"
    code = (
        "import pathlib, subprocess, sys\n"
        "detached = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True\n"
        ")\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(detached.pid))\n"
        "print('before detach')\n"
    )
    try:
        started = time.monotonic()
        async with live_exec_host() as host:
            result, _payload = await run_on_exec_host(
                code,
                exec_context(_AGENT_ID),
                asyncio.Event(),
                30.0,
                exec_dir=tmp_path / "exec",
                parent=real_parent(),
                runner=host.link,
                accumulation_max_chars=1_000_000,
                ids=_IDS,
                settings=EXEC_TEST_SETTINGS,
            )

        assert isinstance(result, ExecDone), result.output
        assert "before detach" in result.output
        assert time.monotonic() - started < 25
    finally:
        if pid_file.exists():
            psutil.Process(int(pid_file.read_text())).kill()


async def test_a_child_that_cannot_be_spawned_crashes_the_exec_without_a_child(
    tmp_path: Path,
) -> None:
    async with live_exec_host() as host:
        outcome, _ = await run_on_exec_host(
            "raise AssertionError('must never execute')",
            exec_context(None),
            asyncio.Event(),
            2,
            exec_dir=tmp_path,
            parent=real_parent(cwd=tmp_path / "absent"),
            runner=host.link,
            accumulation_max_chars=1_000_000,
            ids=_IDS,
            settings=EXEC_TEST_SETTINGS,
        )
    assert isinstance(outcome, ExecCrashed)
    assert "could not be spawned" in outcome.output
