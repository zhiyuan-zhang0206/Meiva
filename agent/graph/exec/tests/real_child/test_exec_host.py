# meiva:note
# The Execution Host's process topology, proven with real processes: every exec child is a child
# of `meiva_exec`, which is a child of the host (here the test process); no child runs user code
# before the host registers it; losing the Execution Host loses its in-flight runs and respawns
# it at once; closing the host side stops the units; a crash loop turns its health down.

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from uuid import uuid4

import psutil

from agent.execution.tests.launch import EXEC_TEST_SETTINGS
from agent.graph.exec._exec_host import RunIds, run_on_exec_host
from agent.graph.exec._result import ExecChildError, ExecCrashed, ExecDone, ExecResult
from agent.graph.exec.tests.exec_host import TEST_AGENT, live_exec_host
from agent.graph.exec.tests.process_inputs import real_parent
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva.tests.fixtures.pin_agent import exec_context
from meiva_exec.supervisor import (
    AgentExecLink,
    ExecHostLaunch,
    SupervisorPorts,
    running_exec_host,
)

_AGENT_ID = 424242


def _ids() -> RunIds:
    return RunIds(uuid4(), uuid4(), uuid4())


async def _run(
    tmp_path: Path,
    link: AgentExecLink,
    code: str,
    *,
    cancel: asyncio.Event | None = None,
    timeout: float = 30.0,
) -> ExecResult:
    result, _payload = await run_on_exec_host(
        code,
        exec_context(_AGENT_ID),
        cancel or asyncio.Event(),
        timeout,
        exec_dir=tmp_path / "exec",
        parent=real_parent(),
        runner=link,
        accumulation_max_chars=1_000_000,
        ids=_ids(),
        settings=EXEC_TEST_SETTINGS,
    )
    return result


def _write_pid(path: Path) -> str:
    return f"import os, pathlib\npathlib.Path({str(path)!r}).write_text(str(os.getpid()))\n"


async def _wait_for_file(path: Path, timeout_s: float = 20.0) -> str:
    deadline = time.monotonic() + timeout_s
    while not path.exists() or not path.read_text():
        assert time.monotonic() < deadline, f"{path} was never written"
        await asyncio.sleep(0.05)
    return path.read_text()


async def _wait_gone(pid: int, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return
        except psutil.NoSuchProcess:
            return
        assert time.monotonic() < deadline, f"process {pid} is still alive"
        await asyncio.sleep(0.05)


def _is_exec_lost(result: ExecResult) -> bool:
    return (
        isinstance(result, ExecCrashed)
        and isinstance(result.exc, ExecChildError)
        and result.exc.exc_type == "exec_lost"
    )


async def test_an_exec_child_is_a_child_of_the_execution_host_which_is_a_child_of_the_host(
    tmp_path: Path,
) -> None:
    ppid_file = tmp_path / "ppid"
    code = f"import os, pathlib\npathlib.Path({str(ppid_file)!r}).write_text(str(os.getppid()))\n"

    async with live_exec_host() as host:
        exec_host_pid = host.supervisor.pid
        assert exec_host_pid is not None
        exec_host = psutil.Process(exec_host_pid)
        assert exec_host.ppid() == os.getpid()
        assert "meiva_exec" in exec_host.cmdline()

        result = await _run(tmp_path, host.link, code)

    assert isinstance(result, ExecDone)
    assert int(ppid_file.read_text()) == exec_host_pid


async def test_no_user_code_runs_before_the_host_registers_the_child(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    seen: list[tuple[int, bool]] = []

    @contextmanager
    def slow_registration(pid: int) -> Generator[None]:
        # Blocking on purpose: the child is already spawned and must still be held at its gate.
        time.sleep(0.5)
        seen.append((pid, marker.exists()))
        yield

    async with live_exec_host(registrar=slow_registration) as host:
        result = await _run(tmp_path, host.link, _write_pid(marker))

    assert isinstance(result, ExecDone)
    assert len(seen) == 1
    pid, ran_before_registration = seen[0]
    assert not ran_before_registration
    assert int(marker.read_text()) == pid


async def test_a_child_the_host_cannot_register_never_runs(tmp_path: Path) -> None:
    marker = tmp_path / "ran"

    def refusing(_pid: int) -> AbstractContextManager[None]:
        raise RuntimeError("registration refused")

    async with live_exec_host(registrar=refusing) as host:
        result = await _run(tmp_path, host.link, _write_pid(marker))

    assert _is_exec_lost(result)
    await asyncio.sleep(0.3)
    assert not marker.exists()


async def test_losing_the_execution_host_loses_its_runs_and_respawns_it(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    code = _write_pid(pid_file) + "import time\ntime.sleep(60)\n"

    async with live_exec_host() as host:
        first = host.supervisor.pid
        assert first is not None
        running = asyncio.create_task(_run(tmp_path, host.link, code))
        child = int(await _wait_for_file(pid_file))

        os.kill(first, signal.SIGKILL)
        lost = await asyncio.wait_for(running, 15.0)

        assert _is_exec_lost(lost)
        await _wait_gone(child)
        deadline = time.monotonic() + 10.0
        while host.supervisor.pid in (None, first):
            assert time.monotonic() < deadline, "the Execution Host was not respawned"
            await asyncio.sleep(0.05)
        assert host.supervisor.health()["status"] == "ok"

        after = await _run(tmp_path, host.link, "print('after the loss')")

    assert isinstance(after, ExecDone)
    assert after.output == "after the loss\n"


async def test_closing_the_host_side_stops_the_units(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    code = _write_pid(pid_file) + "import time\ntime.sleep(60)\n"

    async with live_exec_host() as host:
        exec_host_pid = host.supervisor.pid
        assert exec_host_pid is not None
        running = asyncio.create_task(_run(tmp_path, host.link, code))
        child = int(await _wait_for_file(pid_file))

    await _wait_gone(child)
    await _wait_gone(exec_host_pid)
    result = await asyncio.wait_for(running, 15.0)
    assert not isinstance(result, ExecDone)


async def test_a_crash_loop_turns_the_execution_host_health_down(tmp_path: Path) -> None:
    # `false` exits at once whatever its arguments: every life of this Execution Host is a crash.
    launch = ExecHostLaunch("/usr/bin/false", dict(os.environ), tmp_path)
    ports = SupervisorPorts(SYSTEM_PROCESS_CONTROL, time.monotonic)

    async with running_exec_host(launch, ports) as supervisor:
        link = await supervisor.attach(TEST_AGENT, None)
        deadline = time.monotonic() + 20.0
        while not supervisor.failed:
            assert time.monotonic() < deadline, "the crash loop never stopped the respawns"
            await asyncio.sleep(0.05)

        assert supervisor.health()["status"] == "down"
        assert _is_exec_lost(await _run(tmp_path, link, "print('never')"))
