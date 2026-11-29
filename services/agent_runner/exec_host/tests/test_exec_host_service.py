from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import sys
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest

from base.clock import SYSTEM_TIMERS, Timers
from base.clock.tests.manual_timers import ManualTimers
from base.config.tests.configuration import defaults
from base.deploy.release import editable_install
from base.host.env.agent_env import AGENT_BIRTH_CONFIG_ENV, AGENT_CONFIG_OVERLAY_ENV
from base.log.tests.log_records import LogRecords
from base.native_process import child_env
from base.native_process.exec_kill_notice import read_notice, write_notice
from base.native_process.os_platform import file_lock
from base.paths import exec_run_dir, run_dir
from base.sessions.exec_host import protocol
from base.sessions.exec_host.paths import lock_path, service_socket_path
from services.agent_runner.exec_host import daemon, memory_guard
from services.agent_runner.exec_host.service import ExecHostService


@pytest.mark.parametrize(
    ("birth_config", "config_overlay"),
    [
        (None, None),
        ({}, {}),
        ({"to_user_soft_limit_words": 30}, None),
        (None, {"to_user_soft_limit_words": 30}),
    ],
)
async def test_run_consumes_only_explicit_config_maps(
    tmp_path: Path,
    birth_config: dict[str, object] | None,
    config_overlay: dict[str, object] | None,
) -> None:
    default_word_limit = defaults()("agent", "to_user_soft_limit_words")
    request_path = exec_run_dir(tmp_path) / "1" / "req-config.json"
    result_path = request_path.with_name("res-config.json")
    _write_request_envelope(
        request_path,
        "import json, os\n"
        "from meiva.sdk_surface.settings import agent_setting\n"
        "print('CHILD_CONFIG=' + json.dumps({\n"
        "    'overlay': os.environ.get('MEIVA_AGENT_CONFIG_OVERLAY'),\n"
        "    'birth': os.environ.get('MEIVA_AGENT_BIRTH_CONFIG'),\n"
        "    'word_limit': agent_setting('to_user_soft_limit_words'),\n"
        "}))\n",
    )
    async with _running_service(tmp_path, SYSTEM_TIMERS) as sock_path:
        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        try:
            writer.write(
                protocol.encode(
                    {
                        "id": 1,
                        "method": "run",
                        "agent_id": 1,
                        "request_path": str(request_path),
                        "result_path": str(result_path),
                        "timeout_s": 15.0,
                        "env_overlay": {
                            AGENT_CONFIG_OVERLAY_ENV: json.dumps(
                                {"to_user_soft_limit_words": default_word_limit + 1}
                            ),
                            AGENT_BIRTH_CONFIG_ENV: json.dumps(
                                {"to_user_soft_limit_words": default_word_limit + 2}
                            ),
                        },
                        "config_overlay": config_overlay,
                        "birth_config": birth_config,
                    }
                )
            )
            await writer.drain()
            frames = await _read_frames(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    assert frames[-1]["ok"] is True
    assert frames[-1]["data"]["returncode"] == 0
    output = "".join(frame["data"] for frame in frames if frame.get("type") == "output")
    observed = json.loads(output.split("CHILD_CONFIG=", 1)[1].splitlines()[0])
    assert observed == {
        "overlay": None,
        "birth": None,
        "word_limit": 30 if birth_config or config_overlay else default_word_limit,
    }


def _write_request_envelope(
    path: Path, code: str, *, agent_id: int = 1, timeout_s: float = 10.0
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "v": 1,
        "code": code,
        "agent_id": agent_id,
        "context": {
            "identity": {"agent_id": agent_id, "owns_loop": True, "actor": None},
            "gateway_url": "http://127.0.0.1:8000",
        },
        "timeout_s": timeout_s,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


@contextlib.asynccontextmanager
async def _running_service(
    home: Path, timers: Timers, *, executable: str = sys.executable, source_sha: str | None = None
) -> AsyncGenerator[Path]:
    sock_path = service_socket_path(run_dir(home))
    base_env = {
        **child_env.inherited_process_env(),
        "MEIVA_HOME": str(home),
        "MEIVA_CONFIG_FETCH": "skip",
    }
    service = ExecHostService(
        home=home,
        base_environ=base_env,
        default_cwd=home,
        source_root=editable_install.current_interpreter_source_root(executable),
        timers=timers,
        executable=executable,
        pid=os.getpid(),
        source_sha=source_sha,
    )
    async with asyncio.TaskGroup() as tg:
        tg.create_task(service.serve(sock_path, install_signals=False))
        deadline = time.monotonic() + 5.0
        while not sock_path.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("exec-host socket did not appear")
            await asyncio.sleep(0.01)
        try:
            yield sock_path
        finally:
            service.request_stop()


async def _read_frames(reader: asyncio.StreamReader) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    while True:
        line = await reader.readline()
        if not line:
            break
        msg = protocol.decode_object(line)
        frames.append(msg)
        if "ok" in msg:
            break
    return frames


# meiva:note
# A completed group signal and leader reap do not synchronize descendant exit.
# Wait for the same ESRCH observation, without accepting a still-visible PID.
async def _wait_for_process_exit(pid: int, timeout_s: float = 5.0) -> None:
    async with asyncio.timeout(timeout_s):
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.01)


async def test_process_exit_wait_rejects_a_live_process_at_its_deadline() -> None:
    with pytest.raises(TimeoutError):
        await _wait_for_process_exit(os.getpid(), timeout_s=0)
    os.kill(os.getpid(), 0)


# meiva:note
# The caller names the interpreter. A default would let a caller that forgets the argument
# run the child on whatever interpreter this process happens to be, silently.
def test_service_takes_the_interpreter_from_its_caller() -> None:
    parameter = inspect.signature(ExecHostService).parameters["executable"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert "executable" not in (ExecHostService.__init__.__kwdefaults__ or {})


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [None, "a" * 40])
async def test_ping_returns_process_identity(tmp_path: Path, source: str | None) -> None:
    async with _running_service(tmp_path, SYSTEM_TIMERS, source_sha=source) as sock_path:
        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        try:
            writer.write(protocol.encode({"id": 1, "method": "ping"}))
            await writer.drain()
            line = await reader.readline()
            resp = protocol.decode_object(line)
            assert resp["id"] == 1
            assert resp["ok"] is True
            assert resp["code"] == protocol.OK
            expected: dict[str, object] = {"pid": os.getpid()}
            if source is not None:
                expected.update(name="exec-host", home=str(tmp_path.resolve()), sha=source)
            assert resp["data"] == expected
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_run_streams_output_and_writes_result(tmp_path: Path) -> None:
    async with _running_service(tmp_path, SYSTEM_TIMERS) as sock_path:
        exec_dir = exec_run_dir(tmp_path)
        req_file = exec_dir / "1" / "req-1.json"
        res_file = exec_dir / "1" / "res-1.json"
        _write_request_envelope(req_file, "print('hello exec-host', flush=True)\n")

        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        try:
            writer.write(
                protocol.encode(
                    {
                        "id": 2,
                        "method": "run",
                        "agent_id": 1,
                        "request_path": str(req_file),
                        "result_path": str(res_file),
                        "timeout_s": 15.0,
                        "cwd": str(tmp_path),
                    }
                )
            )
            await writer.drain()
            frames = await _read_frames(reader)
        finally:
            writer.close()
            await writer.wait_closed()

        output_text = "".join(f["data"] for f in frames if f.get("type") == "output")
        assert "hello exec-host" in output_text
        final = frames[-1]
        assert final["ok"] is True
        assert final["data"] == {"returncode": 0, "cancelled": False, "timed_out": False}
        assert res_file.exists()
        envelope = json.loads(res_file.read_text(encoding="utf-8"))
        assert envelope["kind"] == "done"


@pytest.mark.asyncio
async def test_run_reports_the_spawn_failure_of_an_interpreter_that_is_not_there(
    tmp_path: Path,
) -> None:
    missing = str(tmp_path / "no-such-python")
    async with _running_service(tmp_path, SYSTEM_TIMERS, executable=missing) as sock_path:
        exec_dir = exec_run_dir(tmp_path)
        req_file = exec_dir / "1" / "req-missing.json"
        res_file = exec_dir / "1" / "res-missing.json"
        _write_request_envelope(req_file, "print('never runs', flush=True)\n")

        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        try:
            writer.write(
                protocol.encode(
                    {
                        "id": 9,
                        "method": "run",
                        "agent_id": 1,
                        "request_path": str(req_file),
                        "result_path": str(res_file),
                        "timeout_s": 15.0,
                        "cwd": str(tmp_path),
                    }
                )
            )
            await writer.drain()
            frames = await _read_frames(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    final = frames[-1]
    assert final["ok"] is False
    assert "exec subprocess could not be spawned" in final["error"]
    assert not res_file.exists()


@pytest.mark.asyncio
async def test_cancel_mid_run_kills_process_group(tmp_path: Path) -> None:
    async with _running_service(tmp_path, SYSTEM_TIMERS) as sock_path:
        exec_dir = exec_run_dir(tmp_path)
        req_file = exec_dir / "1" / "req-cancel.json"
        res_file = exec_dir / "1" / "res-cancel.json"
        pid_file = tmp_path / "bg.pid"
        code = (
            "import subprocess, sys, time\n"
            "from pathlib import Path\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "print('READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        _write_request_envelope(req_file, code, timeout_s=60.0)

        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        try:
            writer.write(
                protocol.encode(
                    {
                        "id": 3,
                        "method": "run",
                        "agent_id": 1,
                        "request_path": str(req_file),
                        "result_path": str(res_file),
                        "timeout_s": 60.0,
                        "cwd": str(tmp_path),
                    }
                )
            )
            await writer.drain()

            while True:
                line = await reader.readline()
                assert line
                msg = protocol.decode_object(line)
                if msg.get("type") == "output" and "READY" in str(msg.get("data", "")):
                    break

            bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
            writer.write(protocol.encode({"id": 3, "method": "cancel"}))
            await writer.drain()

            frames = await _read_frames(reader)
        finally:
            writer.close()
            await writer.wait_closed()

        final = frames[-1]
        assert final["ok"] is True
        assert final["data"]["cancelled"] is True
        assert final["data"]["timed_out"] is False
        await _wait_for_process_exit(bg_pid)
        with pytest.raises(ProcessLookupError):
            os.kill(bg_pid, 0)


# meiva:note
# A leader that ignores SIGTERM outlives the grace window and is SIGKILLed (under manual timers an
# ordinary leader may too: the grace elapses in a few loop turns). The exec host serves every agent
# on the machine and binds none to its logger, so the kill report names the request's agent itself;
# the exec-subprocess-killed alert groups by that agent id.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("startup_delay", "ignores_sigterm"), [(0.0, False), (2.0, False), (0.0, True)]
)
async def test_timeout_kills_process_group(
    tmp_path: Path, startup_delay: float, ignores_sigterm: bool, loguru_records: LogRecords
) -> None:
    timers = ManualTimers()
    async with _running_service(tmp_path, timers) as sock_path:
        exec_dir = exec_run_dir(tmp_path)
        req_file = exec_dir / "1" / "req-timeout.json"
        res_file = exec_dir / "1" / "res-timeout.json"
        pid_file = tmp_path / "bg-timeout.pid"
        code = (
            (
                "import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                if ignores_sigterm
                else ""
            )
            + "import subprocess, sys, time\n"
            "from pathlib import Path\n"
            f"time.sleep({startup_delay!r})\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "print('TIMEOUT_CHILD_READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        _write_request_envelope(req_file, code, timeout_s=60.0)

        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        try:
            writer.write(
                protocol.encode(
                    {
                        "id": 4,
                        "method": "run",
                        "agent_id": 1,
                        "request_path": str(req_file),
                        "result_path": str(res_file),
                        "timeout_s": 1.5,
                        "cwd": str(tmp_path),
                    }
                )
            )
            await writer.drain()
            async with asyncio.timeout(15.0):
                while True:
                    line = await reader.readline()
                    assert line
                    msg = protocol.decode_object(line)
                    if msg.get("type") == "output" and "TIMEOUT_CHILD_READY" in str(
                        msg.get("data", "")
                    ):
                        break
            bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
            os.kill(bg_pid, 0)
            timers.advance(1.5)
            frames = await _read_frames(reader)
        finally:
            writer.close()
            await writer.wait_closed()

        final = frames[-1]
        assert final["ok"] is True
        assert final["data"]["cancelled"] is False
        assert final["data"]["timed_out"] is True
        await _wait_for_process_exit(bg_pid)
        with pytest.raises(ProcessLookupError):
            os.kill(bg_pid, 0)
    killed = [
        event["extra"]["agent_id"] for event in loguru_records.events("exec_subprocess_killed")
    ]
    assert set(killed) <= {1}
    assert killed or not ignores_sigterm


@pytest.mark.asyncio
async def test_client_disconnect_kills_process_group(tmp_path: Path) -> None:
    async with _running_service(tmp_path, SYSTEM_TIMERS) as sock_path:
        exec_dir = exec_run_dir(tmp_path)
        req_file = exec_dir / "1" / "req-disc.json"
        res_file = exec_dir / "1" / "res-disc.json"
        pid_file = tmp_path / "bg-disc.pid"
        code = (
            "import subprocess, sys, time\n"
            "from pathlib import Path\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "print('STARTED', flush=True)\n"
            "time.sleep(60)\n"
        )
        _write_request_envelope(req_file, code, timeout_s=60.0)

        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        writer.write(
            protocol.encode(
                {
                    "id": 5,
                    "method": "run",
                    "agent_id": 1,
                    "request_path": str(req_file),
                    "result_path": str(res_file),
                    "timeout_s": 60.0,
                    "cwd": str(tmp_path),
                }
            )
        )
        await writer.drain()

        while True:
            line = await reader.readline()
            assert line
            msg = protocol.decode_object(line)
            if msg.get("type") == "output" and "STARTED" in str(msg.get("data", "")):
                break

        bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
        writer.close()
        await writer.wait_closed()

        await _wait_for_process_exit(bg_pid)
        with pytest.raises(ProcessLookupError):
            os.kill(bg_pid, 0)


def test_duplicate_daemon_startup_fails_fast_with_lock(tmp_path: Path) -> None:
    run = run_dir(tmp_path)
    run.mkdir(parents=True, exist_ok=True)
    with file_lock(lock_path(run), timeout_s=0):
        assert daemon.run_with_home(tmp_path, default_cwd=tmp_path) == 1


def test_memory_guard_selects_largest_domain_and_writes_notice(tmp_path: Path) -> None:
    res_small = tmp_path / "res-small.json"
    res_big = tmp_path / "res-big.json"
    small = memory_guard.ExecDomain(
        pid=100, create_time=1.0, agent_id=1, result_path=res_small, footprint=1024**3
    )
    big = memory_guard.ExecDomain(
        pid=200, create_time=1.0, agent_id=2, result_path=res_big, footprint=4 * 1024**3
    )
    assert memory_guard.select_victim("normal", [small, big]) is None
    chosen = memory_guard.select_victim("critical", [small, big])
    assert chosen is not None
    victim, notice = chosen
    assert victim == big
    write_notice(victim.result_path, notice)
    assert read_notice(res_big) == notice
    assert "4.0 GiB" in notice
