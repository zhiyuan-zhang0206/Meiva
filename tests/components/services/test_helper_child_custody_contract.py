"""Contract: the permissions helper's Swift source, compiled with tests/components/services/helper_child_custody.swift, cannot race owned signal delivery; a restarted helper adopts its running children by PID and start time."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil
import pytest

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.native_process.ownership import OwnedProcess, stable_create_time
from meiva_meta_harness.desktop.permissions_helper import lifecycle
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperClient
from meiva_meta_harness.host.permissions_helper.grants.probe import stop_child_on_timeout

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swiftc") is None,
    reason="native helper daemon contract requires swiftc",
)


def test_helper_native_reaping_cannot_race_owned_signal_delivery(tmp_path: Path) -> None:
    # Compile the actual spawn/session implementation without the GUI server.
    # Test barriers widen the old race, without runtime hooks.
    children = "".join(
        (lifecycle.SWIFT_DIR / name).read_text() for name in ("Wire.swift", "Sessions.swift")
    )
    implementation = children.replace("waitpid(", "observedWaitpid(").replace(
        "killpg(child.pid, signalValue)", "pausedSessionSignal(child.pid, signalValue)"
    )
    fixture = Path(__file__).with_name("helper_child_custody.swift").read_text()
    program = tmp_path / "custody.swift"
    program.write_text(implementation + fixture)
    result = subprocess.run(  # noqa: S603 — private native fixture, no daemon socket, signing or scheduler
        ["swift", str(program), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "foreign-child isolation passed" in result.stdout


def _as_dict(value: object) -> dict[str, object]:
    assert is_object_dict(value), f"expected JSON object, got {value!r}"
    return value


def _as_list(value: object) -> list[object]:
    assert is_object_list(value), f"expected JSON list, got {value!r}"
    return value


def _as_int(value: object) -> int:
    assert isinstance(value, int) and not isinstance(value, bool), f"expected int, got {value!r}"
    return value


def _as_float(value: object) -> float:
    assert isinstance(value, (int, float)) and not isinstance(value, bool), (
        f"expected float, got {value!r}"
    )
    return float(value)


def _request(sock: Path, method: str, **arguments: object) -> dict[str, object]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        connection.connect(str(sock))
        connection.sendall(json.dumps({"id": 1, "method": method, **arguments}).encode() + b"\n")
        return _as_dict(object_of(json.loads, connection.makefile("rb").readline()))


def _start_daemon(executable: Path, env: dict[str, str], sock: Path) -> subprocess.Popen[bytes]:
    process = subprocess.Popen(  # noqa: S603 — private compiled helper fixture
        [str(executable)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    deadline = time.monotonic() + 10
    while True:
        assert process.poll() is None and time.monotonic() < deadline, "helper did not start"
        try:
            reply = _request(sock, "ping")
        except OSError:
            time.sleep(0.02)
            continue
        if reply.get("ok") is True:
            assert _as_dict(reply["result"])["pid"] == process.pid
            return process
        time.sleep(0.02)


@pytest.fixture(scope="module")
def restart_daemon(tmp_path_factory: pytest.TempPathFactory) -> Path:
    work = tmp_path_factory.mktemp("helper-restart")
    for path in lifecycle.HelperSources().swift_files():
        shutil.copy(path, work)
    server, executable = work / "Server.swift", work / "helper"
    source = server.read_text()
    for hook in ("    reportResponsiblePID()\n", "    registerPermissions()\n"):
        assert hook in source, hook
        source = source.replace(hook, "")
    server.write_text(source)
    compiled = subprocess.run(  # noqa: S603 — private native fixture, no signing or scheduler
        ["swiftc", *map(str, sorted(work.glob("*.swift"))), "-o", str(executable)],
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert compiled.returncode == 0, compiled.stderr.decode()
    return executable


def _spawn_args(home: Path, name: str, argv: list[str]) -> dict[str, object]:
    return {
        "name": name,
        "argv": argv,
        "env": {},
        "cwd": str(home),
        "stdout": str(home / f"{name}.out"),
        "stderr": str(home / f"{name}.err"),
    }


def _wait_until_gone(sock: Path, name: str, message: str) -> None:
    deadline = time.monotonic() + 5
    while True:
        assert time.monotonic() < deadline, message
        alive = _as_dict(_request(sock, "session_has", name=name)["result"])["alive"]
        listed = _as_list(_as_dict(_request(sock, "session_list", prefix="")["result"])["sessions"])
        if not alive and all(_as_dict(entry)["name"] != name for entry in listed):
            return
        time.sleep(0.02)


def _create_time(pid: int) -> float:
    return stable_create_time(psutil.Process(pid), macos=True)


def _stop_process(pid: int, create_time: float) -> None:
    with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        if _create_time(pid) == create_time:
            psutil.Process(pid).kill()


def _stop_helper(process: subprocess.Popen[bytes] | None) -> None:
    if process is not None and process.poll() is None:
        process.kill()
        process.wait(timeout=5)


def _helper_environment(sock: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        MEIVA_PERMISSIONS_HELPER_SOCKET=str(sock),
    )
    return env


def _assert_adopted_child_restart(
    sock: Path,
    spawn_args: dict[str, object],
    pid: int,
    create_time: float,
) -> None:
    assert _as_dict(_request(sock, "session_has", name="fixture")["result"])["alive"] is True
    listed = _as_list(_as_dict(_request(sock, "session_list", prefix="")["result"])["sessions"])
    assert listed == [{"name": "fixture", "pid": pid, "alive": True}]
    again = _as_dict(_request(sock, "spawn", **spawn_args)["result"])
    assert again == {"pid": pid, "reused": True, "create_time": create_time}

    table = Path(str(sock) + ".children.json")
    assert stat.S_IMODE(table.stat().st_mode) == 0o600
    assert _as_dict(_request(sock, "signal", name="fixture", sig=9)["result"])["sent"] is True
    _wait_until_gone(sock, "fixture", "adopted child did not exit")
    assert _as_dict(_request(sock, "session_list", prefix="")["result"])["sessions"] == []


@pytest.mark.requires_host("darwin")
def test_helper_restart_readopts_live_children(restart_daemon: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="meiva-readopt-", dir="/tmp") as directory:
        home = Path(directory).resolve()
        sock = home / "helper.sock"
        env = _helper_environment(sock)
        spawn_args = _spawn_args(home, "fixture", ["/bin/sleep", "60"])
        first_helper: subprocess.Popen[bytes] | None = None
        second_helper: subprocess.Popen[bytes] | None = None
        pid = 0
        create_time = 0.0
        try:
            first_helper = _start_daemon(restart_daemon, env, sock)
            first = _request(sock, "spawn", **spawn_args)
            result = _as_dict(first["result"])
            assert first["ok"] is True and result["reused"] is False
            pid, create_time = _as_int(result["pid"]), _as_float(result["create_time"])
            assert psutil.Process(pid).is_running()
            assert create_time == _create_time(pid)

            first_helper.kill()
            first_helper.wait(timeout=5)
            assert psutil.Process(pid).is_running(), "helper restart must leave children running"

            second_helper = _start_daemon(restart_daemon, env, sock)
            _assert_adopted_child_restart(sock, spawn_args, pid, create_time)
        finally:
            _stop_helper(first_helper)
            _stop_helper(second_helper)
            _stop_process(pid, create_time)


@pytest.mark.requires_host("darwin")
def test_named_helper_timeout_kills_the_child_group(restart_daemon: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="meiva-group-", dir="/tmp") as directory:
        home = Path(directory).resolve()
        sock = home / "helper.sock"
        helper = _start_daemon(restart_daemon, _helper_environment(sock), sock)
        name = "timed-out"
        parent: OwnedProcess | None = None
        nested: OwnedProcess | None = None
        try:
            argv = ["/bin/sh", "-c", '/bin/sleep 60 & echo "$!"; wait']
            client = PermissionsHelperClient(sock)
            spawned = _as_dict(_request(sock, "spawn", **_spawn_args(home, name, argv))["result"])
            parent = OwnedProcess.capture(psutil.Process(_as_int(spawned["pid"])))
            deadline = time.monotonic() + 5
            output = home / f"{name}.out"
            while not (pid_text := output.read_text().strip()):
                assert time.monotonic() < deadline, "nested child did not start"
                time.sleep(0.02)
            nested = OwnedProcess.capture(psutil.Process(int(pid_text)))
            assert os.getpgid(nested.pid) == parent.pid
            stop_child_on_timeout(client, name)
            _wait_until_gone(sock, name, "named child survived timeout")
            while nested.live():
                assert time.monotonic() < deadline, "nested child survived group signal"
                time.sleep(0.02)
        finally:
            for identity in (nested, parent):
                if identity is not None:
                    identity.send_signal(9)
            _stop_helper(helper)


@pytest.mark.requires_host("darwin")
def test_helper_restart_refuses_a_recycled_pid(restart_daemon: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="meiva-readopt-", dir="/tmp") as directory:
        home = Path(directory).resolve()
        sock = home / "helper.sock"
        env = _helper_environment(sock)
        foreign = subprocess.Popen(["/bin/sleep", "30"])
        helper: subprocess.Popen[bytes] | None = None
        reclaimed: tuple[int, float] | None = None
        try:
            birth = _create_time(foreign.pid)
            seconds = int(birth)
            micros = round((birth - seconds) * 1_000_000)
            stale = {
                "ghost": {
                    "pid": foreign.pid,
                    "startSec": seconds - 5,
                    "startUsec": micros,
                }
            }
            Path(str(sock) + ".children.json").write_text(json.dumps(stale))
            helper = _start_daemon(restart_daemon, env, sock)
            assert _as_dict(_request(sock, "session_has", name="ghost")["result"])["alive"] is False
            assert _as_dict(_request(sock, "session_list", prefix="")["result"])["sessions"] == []
            reply = _as_dict(
                _request(sock, "spawn", **_spawn_args(home, "ghost", ["/bin/sleep", "30"]))[
                    "result"
                ]
            )
            assert reply["reused"] is False and reply["pid"] != foreign.pid
            reclaimed = (_as_int(reply["pid"]), _as_float(reply["create_time"]))
            assert reclaimed[1] == _create_time(reclaimed[0])
            assert _as_dict(_request(sock, "signal", name="ghost", sig=9)["result"])["sent"] is True
            _wait_until_gone(sock, "ghost", "reclaimed child did not exit")
        finally:
            foreign.kill()
            foreign.wait(timeout=5)
            _stop_helper(helper)
            if reclaimed is not None:
                _stop_process(*reclaimed)


@pytest.mark.requires_host("darwin")
@pytest.mark.parametrize(
    "contents",
    [
        "{this is not json",
        json.dumps({"bad": {"pid": 0, "startSec": 1, "startUsec": 0}}),
    ],
    ids=["corrupt-json", "invalid-entry"],
)
def test_helper_starts_with_a_corrupt_child_table(restart_daemon: Path, contents: str) -> None:
    with tempfile.TemporaryDirectory(prefix="meiva-readopt-", dir="/tmp") as directory:
        home = Path(directory).resolve()
        sock = home / "helper.sock"
        env = _helper_environment(sock)
        table = Path(str(sock) + ".children.json")
        corrupt = Path(str(table) + ".corrupt")
        table.write_text(contents)
        helper: subprocess.Popen[bytes] | None = None
        recovered: tuple[int, float] | None = None
        try:
            helper = _start_daemon(restart_daemon, env, sock)
            assert corrupt.read_text() == contents
            assert _as_dict(_request(sock, "session_has", name="bad")["result"])["alive"] is False
            assert _as_dict(_request(sock, "session_list", prefix="")["result"])["sessions"] == []
            reply = _as_dict(
                _request(sock, "spawn", **_spawn_args(home, "recovered", ["/bin/sleep", "30"]))[
                    "result"
                ]
            )
            assert reply["reused"] is False
            recovered = (_as_int(reply["pid"]), _as_float(reply["create_time"]))
            assert (
                _as_dict(_request(sock, "session_has", name="recovered")["result"])["alive"] is True
            )
            records = _as_dict(object_of(json.loads, table.read_text()))
            assert list(records) == ["recovered"]
            assert _as_dict(records["recovered"])["pid"] == recovered[0]
            assert (
                _as_dict(_request(sock, "signal", name="recovered", sig=9)["result"])["sent"]
                is True
            )
            _wait_until_gone(sock, "recovered", "recovered child did not exit")
        finally:
            _stop_helper(helper)
            if recovered is not None:
                _stop_process(*recovered)


@pytest.mark.requires_host("darwin")
def test_helper_drops_a_child_that_exits_while_it_is_down(restart_daemon: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="meiva-readopt-", dir="/tmp") as directory:
        home = Path(directory).resolve()
        sock = home / "helper.sock"
        env = _helper_environment(sock)
        spawn_args = _spawn_args(home, "ephemeral", ["/bin/sleep", "60"])
        first_helper: subprocess.Popen[bytes] | None = None
        second_helper: subprocess.Popen[bytes] | None = None
        pid = 0
        create_time = 0.0
        try:
            first_helper = _start_daemon(restart_daemon, env, sock)
            spawned = _as_dict(_request(sock, "spawn", **spawn_args)["result"])
            pid, create_time = _as_int(spawned["pid"]), _as_float(spawned["create_time"])
            first_helper.kill()
            first_helper.wait(timeout=5)
            psutil.Process(pid).kill()
            deadline = time.monotonic() + 5
            while True:
                try:
                    if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                        break
                except psutil.NoSuchProcess:
                    break
                assert time.monotonic() < deadline, "child did not exit while helper was down"
                time.sleep(0.02)

            second_helper = _start_daemon(restart_daemon, env, sock)
            assert (
                _as_dict(_request(sock, "session_has", name="ephemeral")["result"])["alive"]
                is False
            )
            assert _as_dict(_request(sock, "session_list", prefix="")["result"])["sessions"] == []
        finally:
            _stop_helper(first_helper)
            _stop_helper(second_helper)
            _stop_process(pid, create_time)


@pytest.mark.requires_host("darwin")
def test_spawn_persist_failure_errors_and_retry_reuses_the_child(
    restart_daemon: Path,
) -> None:
    with tempfile.TemporaryDirectory(prefix="meiva-readopt-", dir="/tmp") as directory:
        home = Path(directory).resolve()
        sock = home / "helper.sock"
        env = _helper_environment(sock)
        table = Path(str(sock) + ".children.json")
        pid_file = home / "child.pid"
        spawn_args = _spawn_args(
            home,
            "durable",
            ["/bin/sh", "-c", f"echo $$ > {pid_file}; exec /bin/sleep 60"],
        )
        helper: subprocess.Popen[bytes] | None = None
        pid = 0
        create_time = 0.0
        try:
            helper = _start_daemon(restart_daemon, env, sock)
            table.mkdir()
            failed = _request(sock, "spawn", **spawn_args)
            assert failed["ok"] is False
            deadline = time.monotonic() + 5
            while not pid_file.exists():
                assert time.monotonic() < deadline, "spawned child did not report its pid"
                time.sleep(0.02)
            pid = int(pid_file.read_text())
            create_time = _create_time(pid)
            assert psutil.Process(pid).is_running()
            table.rmdir()

            retried = _request(sock, "spawn", **spawn_args)
            assert retried["ok"] is True
            assert retried["result"] == {
                "pid": pid,
                "reused": True,
                "create_time": create_time,
            }
            assert table.is_file()
            assert (
                _as_dict(_request(sock, "signal", name="durable", sig=9)["result"])["sent"] is True
            )
            _wait_until_gone(sock, "durable", "persisted child did not exit")
        finally:
            _stop_helper(helper)
            if pid:
                _stop_process(pid, create_time)
