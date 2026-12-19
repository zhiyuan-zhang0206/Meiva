from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Generator
from dataclasses import dataclass, replace
from pathlib import Path

import psutil
import pytest

from base.clock import SYSTEM_TIMERS
from base.host.permissions_helper.client import PermissionsHelperClient
from base.native_process.kernel_identity import pid_starttime_ticks
from base.sessions import helperproc
from base.sessions.record import SessionRecord


@contextlib.contextmanager
def _helper_socket_server(
    handler: Callable[[dict[str, object]], dict[str, object]],
) -> Generator[PermissionsHelperClient]:
    # meiva:note
    # Serve the permissions-helper JSON-line protocol over a real Unix domain socket so tests exercise PermissionsHelperClient.spawn_process end-to-end without subclassing the client.
    # meiva:link tests/harness/docs/helper-process-tests.md
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mhp-") as temp_dir:
        sock_path = Path(temp_dir) / "helper.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sock_path))
        server.listen(8)
        server.settimeout(0.2)
        stop = threading.Event()

        def serve() -> None:
            while not stop.is_set():
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    buf = bytearray()
                    while not buf.endswith(b"\n"):
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                    if not buf:
                        continue
                    req = json.loads(buf.decode("utf-8"))
                    reply = handler(req)
                    conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield PermissionsHelperClient(sock_path)
        finally:
            stop.set()
            server.close()
            thread.join(timeout=5)


def _current_process_record(*, generation: str | None = None) -> SessionRecord:
    process = psutil.Process()
    return SessionRecord(
        pid=process.pid,
        create_time=helperproc.read_process_table(process.pid).create_time,
        cmd="test command",
        cwd="/test",
        started_at=123.0,
        starttime=pid_starttime_ticks(process.pid),
        generation=generation,
    )


# meiva:link tests/harness/docs/helper-process-tests.md
def test_new_session_preserves_login_shell_env_stderr_and_record(
    unit_home: Path,
) -> None:
    from base.sessions import env_forwarding

    calls: list[dict[str, object]] = []

    def handle_spawn(req: dict[str, object]) -> dict[str, object]:
        calls.append(
            {
                "name": req["name"],
                "argv": req["argv"],
                "env": req["env"],
                "cwd": req["cwd"],
                "stdout": req["stdout"],
                "stderr": req["stderr"],
            }
        )
        return {
            "ok": True,
            "result": {
                "pid": os.getpid(),
                "reused": False,
                "create_time": helperproc.read_process_table(os.getpid()).create_time,
            },
        }

    prefix = env_forwarding.venv_activation_prefix()
    stderr = unit_home / "logs" / "service.stderr.log"
    with _helper_socket_server(handle_spawn) as fake_client:
        backend = helperproc.HelperProcSessionBackend(
            lambda: fake_client,
            SYSTEM_TIMERS,
            unit_home,
            process_reader=helperproc.read_process_table,
        )

        assert backend.new_session(
            "meiva-service",
            "python -m services.example.daemon",
            unit_home,
            env={"MEIVA_TEST": "forwarded"},
            stderr_append=stderr,
        )
        assert calls == [
            {
                "name": "meiva-service",
                "argv": [
                    "/bin/bash",
                    "-lc",
                    f"cd {unit_home.as_posix()} && {prefix}exec python -m services.example.daemon",
                ],
                "env": {"MEIVA_TEST": "forwarded"},
                "cwd": str(unit_home),
                "stdout": str(unit_home / "logs" / "meiva-service.out.log"),
                "stderr": str(stderr),
            }
        ]
        record = SessionRecord.read(unit_home / "run" / "sessions" / "meiva-service.json")
        assert record is not None
        assert record.pid == os.getpid()
        assert record.cmd == "python -m services.example.daemon"
        assert backend.has_session("meiva-service")

        assert backend.new_session(
            "meiva-service",
            "python -m services.example.daemon",
            unit_home,
            env={"MEIVA_TEST": "forwarded"},
        )
        assert len(calls) == 1


def test_the_records_and_transcripts_live_under_the_home_the_backend_was_given(
    unit_home: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other-home"
    other.mkdir()

    def handle_spawn(_req: dict[str, object]) -> dict[str, object]:
        return {
            "ok": True,
            "result": {
                "pid": os.getpid(),
                "reused": False,
                "create_time": helperproc.read_process_table(os.getpid()).create_time,
            },
        }

    with _helper_socket_server(handle_spawn) as fake_client:
        backend = helperproc.HelperProcSessionBackend(
            lambda: fake_client,
            SYSTEM_TIMERS,
            other,
            process_reader=helperproc.read_process_table,
        )

        assert backend.new_session("meiva-service", "true", other, env={})

        assert SessionRecord.read(other / "run" / "sessions" / "meiva-service.json") is not None
        assert not (unit_home / "run" / "sessions" / "meiva-service.json").exists()
        assert backend.session_log_path("meiva-service") == other / "logs" / "meiva-service.out.log"


def test_new_session_preserves_argv_and_non_login_shell(
    unit_home: Path,
) -> None:
    calls: list[object] = []

    def handle_spawn(req: dict[str, object]) -> dict[str, object]:
        calls.append(req["argv"])
        return {
            "ok": True,
            "result": {
                "pid": os.getpid(),
                "reused": False,
                "create_time": helperproc.read_process_table(os.getpid()).create_time,
            },
        }

    argv = [sys.executable, "-m", "services.agent_runner.agent_host"]
    with _helper_socket_server(handle_spawn) as fake_client:
        backend = helperproc.HelperProcSessionBackend(
            lambda: fake_client,
            SYSTEM_TIMERS,
            unit_home,
            process_reader=helperproc.read_process_table,
        )
        assert backend.new_session("meiva-agent", argv, unit_home, env={})
        assert backend.new_session(
            "meiva-shell-command",
            "echo direct",
            unit_home,
            env={},
            login_shell=False,
        )
    assert calls == [argv, ["/bin/sh", "-c", "echo direct"]]


def test_spawn_failure_is_loud_and_has_no_fallback(
    unit_home: Path,
) -> None:
    def refuse_spawn(_req: dict[str, object]) -> dict[str, object]:
        return {"ok": False, "error": "socket refused"}

    with (
        _helper_socket_server(refuse_spawn) as fake_client,
        pytest.raises(
            RuntimeError, match=r"helper is down or refused.*meiva permissions status.*helper log"
        ),
    ):
        helperproc.HelperProcSessionBackend(
            lambda: fake_client,
            SYSTEM_TIMERS,
            unit_home,
            process_reader=helperproc.read_process_table,
        ).new_session("meiva-service", "echo nope", unit_home, env={})


def test_record_registry_drives_list_timestamps_and_generation(unit_home: Path) -> None:
    sessions = unit_home / "run" / "sessions"
    live = _current_process_record(generation="generation-1")
    dead = SessionRecord(
        pid=999_999_999,
        create_time=-1.0,
        cmd="dead",
        cwd="/test",
        started_at=456.0,
    )
    live.write(sessions / "meiva-live.json")
    dead.write(sessions / "meiva-dead.json")
    backend = helperproc.HelperProcSessionBackend(
        lambda: PermissionsHelperClient("/unused.sock"),
        SYSTEM_TIMERS,
        unit_home,
        process_reader=helperproc.read_process_table,
    )

    assert backend.list_sessions("meiva-") == ["meiva-live"]
    assert not (sessions / "meiva-dead.json").exists()
    assert backend.session_started_at("meiva-live") == 123.0
    assert backend.session_started_ats(["meiva-live", "missing"]) == {
        "meiva-live": 123.0,
        "missing": None,
    }
    assert backend.session_generation("meiva-live") == "generation-1"
    assert backend.session_log_path("meiva-live") == unit_home / "logs" / "meiva-live.out.log"


def _spawn_sleep_child() -> subprocess.Popen[bytes]:
    # meiva:note
    # Re-enter this test file in sleep mode so signal and parent-chain tests exercise real OS processes without `python -c`.
    return subprocess.Popen([sys.executable, __file__, "sleep"])  # noqa: S603


def test_kill_signals_record_pid_and_unlinks_only_after_confirmed_death(
    unit_home: Path,
) -> None:
    child = _spawn_sleep_child()
    try:
        record = replace(_current_process_record(), pid=child.pid)
        record = replace(
            record,
            create_time=helperproc.read_process_table(child.pid).create_time,
            starttime=pid_starttime_ticks(child.pid),
        )
        path = unit_home / "run" / "sessions" / "meiva-live.json"
        record.write(path)

        assert helperproc.HelperProcSessionBackend(
            lambda: PermissionsHelperClient("/unused.sock"),
            SYSTEM_TIMERS,
            unit_home,
            process_reader=helperproc.read_process_table,
        ).kill_session("meiva-live", graceful=True, timeout=10.0) == (True, "graceful")
        assert child.wait(timeout=10) == -signal.SIGTERM
        assert not path.exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


# meiva:link tests/harness/docs/helper-process-tests.md
def test_graceful_delivery_accepts_the_recorded_birth(
    unit_home: Path,
) -> None:
    child = _spawn_sleep_child()
    try:
        recorded = SessionRecord(
            pid=child.pid,
            create_time=helperproc.read_process_table(child.pid).create_time,
            cmd="test command",
            cwd="/test",
            started_at=123.0,
            starttime=None,
        )
        recorded.write(unit_home / "run" / "sessions" / "meiva-live.json")

        assert helperproc.HelperProcSessionBackend(
            lambda: PermissionsHelperClient("/unused.sock"),
            SYSTEM_TIMERS,
            unit_home,
            process_reader=helperproc.read_process_table,
        ).graceful_signal("meiva-live", expected=recorded)
        assert child.wait(timeout=10) == -signal.SIGTERM
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_graceful_delivery_refuses_a_recycled_pid_birth(
    unit_home: Path,
) -> None:
    child = _spawn_sleep_child()
    try:
        replaced = SessionRecord(
            pid=child.pid,
            create_time=helperproc.read_process_table(child.pid).create_time + 0.25,
            cmd="test command",
            cwd="/test",
            started_at=123.0,
            starttime=None,
        )
        replaced.write(unit_home / "run" / "sessions" / "meiva-live.json")

        assert not helperproc.HelperProcSessionBackend(
            lambda: PermissionsHelperClient("/unused.sock"),
            SYSTEM_TIMERS,
            unit_home,
            process_reader=helperproc.read_process_table,
        ).graceful_signal("meiva-live", expected=replaced)
        assert child.poll() is None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


# meiva:note
# A process table the test supplies: pid -> the observation read for it, or the error raised.
class _ProcessTable:
    def __init__(self, entries: dict[int, helperproc.ProcessObservation | BaseException]) -> None:
        self._entries = entries

    def __call__(self, pid: int) -> helperproc.ProcessObservation:
        entry = self._entries.get(pid)
        if entry is None:
            raise ProcessLookupError(pid)
        if isinstance(entry, BaseException):
            raise entry
        return entry


def _recording_backend(
    home: Path,
    reader: helperproc.ProcessReader,
    client_factory: Callable[[], PermissionsHelperClient] | None = None,
) -> helperproc.HelperProcSessionBackend:
    return helperproc.HelperProcSessionBackend(
        client_factory or (lambda: PermissionsHelperClient("/unused.sock")),
        SYSTEM_TIMERS,
        home,
        process_reader=reader,
    )


def test_adoption_requires_the_recorded_pid_and_exact_start_time() -> None:
    record = SessionRecord(
        pid=4242,
        create_time=100.25,
        cmd="test command",
        cwd="/test",
        started_at=123.0,
    )
    same = helperproc.ProcessObservation(live=True, create_time=100.25, starttime=None)
    recycled = helperproc.ProcessObservation(live=True, create_time=100.5, starttime=None)
    zombie = helperproc.ProcessObservation(live=False, create_time=100.25, starttime=None)

    assert helperproc.record_is_live(record, read=_ProcessTable({4242: same}))
    assert not helperproc.record_is_live(record, read=_ProcessTable({4242: recycled}))
    assert not helperproc.record_is_live(record, read=_ProcessTable({4242: zombie}))
    assert not helperproc.record_is_live(record, read=_ProcessTable({}))

    linux_record = replace(record, starttime=77)
    same_ticks = helperproc.ProcessObservation(live=True, create_time=999.0, starttime=77)
    recycled_ticks = helperproc.ProcessObservation(live=True, create_time=999.0, starttime=78)
    assert helperproc.record_is_live(linux_record, read=_ProcessTable({4242: same_ticks}))
    assert not helperproc.record_is_live(linux_record, read=_ProcessTable({4242: recycled_ticks}))


def test_list_sessions_discards_a_recycled_pid_record_and_retains_an_unreadable_one(
    unit_home: Path,
) -> None:
    sessions = unit_home / "run" / "sessions"
    record = SessionRecord(
        pid=4242,
        create_time=100.25,
        cmd="test command",
        cwd="/test",
        started_at=123.0,
    )
    record.write(sessions / "meiva-recycled.json")
    backend = _recording_backend(
        unit_home,
        _ProcessTable(
            {4242: helperproc.ProcessObservation(live=True, create_time=100.5, starttime=None)}
        ),
    )
    assert backend.list_sessions("meiva-") == []
    assert not (sessions / "meiva-recycled.json").exists()

    record.write(sessions / "meiva-unreadable.json")
    unreadable = _recording_backend(unit_home, _ProcessTable({4242: PermissionError("denied")}))
    assert unreadable.list_sessions("meiva-") == []
    assert (sessions / "meiva-unreadable.json").exists()


def test_new_session_adopts_the_helpers_reported_birth_for_a_restarted_child(
    unit_home: Path,
) -> None:
    # The helper restarted and reports the already-running child it adopted: same pid,
    # reused=true, and the kernel start time it recorded before the restart.
    child_pid = os.getpid()
    adopted_create_time = 555.5
    spawn_calls: list[dict[str, object]] = []

    def handle_spawn(req: dict[str, object]) -> dict[str, object]:
        spawn_calls.append(req)
        return {
            "ok": True,
            "result": {
                "pid": child_pid,
                "reused": True,
                "create_time": adopted_create_time,
            },
        }

    table = _ProcessTable(
        {child_pid: helperproc.ProcessObservation(live=True, create_time=555.5, starttime=None)}
    )
    with _helper_socket_server(handle_spawn) as fake_client:
        backend = _recording_backend(unit_home, table, lambda: fake_client)

        assert backend.new_session("meiva-adopted", "true", unit_home, env={})
        record = SessionRecord.read(unit_home / "run" / "sessions" / "meiva-adopted.json")
        assert record is not None
        assert record.pid == child_pid
        assert record.create_time == adopted_create_time
        assert backend.has_session("meiva-adopted")
        assert backend.list_sessions("meiva-") == ["meiva-adopted"]

        assert backend.new_session("meiva-adopted", "true", unit_home, env={})
        assert len(spawn_calls) == 1


def test_a_recycled_pid_does_not_hide_a_helper_adopted_child_from_new_session(
    unit_home: Path,
) -> None:
    # A stale record names a pid whose process is now a different birth. The helper
    # still owns the named child and reuses it, so no second process is spawned and
    # the record is corrected to the helper's birth.
    stale = SessionRecord(
        pid=4242,
        create_time=100.25,
        cmd="stale",
        cwd="/test",
        started_at=123.0,
    )
    stale.write(unit_home / "run" / "sessions" / "meiva-live.json")
    spawn_calls: list[object] = []

    def handle_spawn(req: dict[str, object]) -> dict[str, object]:
        spawn_calls.append(req["name"])
        return {
            "ok": True,
            "result": {"pid": 4242, "reused": True, "create_time": 200.5},
        }

    table = _ProcessTable(
        {4242: helperproc.ProcessObservation(live=True, create_time=200.5, starttime=None)}
    )
    with _helper_socket_server(handle_spawn) as fake_client:
        backend = _recording_backend(unit_home, table, lambda: fake_client)

        assert backend.new_session("meiva-live", "true", unit_home, env={})
        assert spawn_calls == ["meiva-live"]
        record = SessionRecord.read(unit_home / "run" / "sessions" / "meiva-live.json")
        assert record is not None and record.create_time == 200.5
        assert backend.has_session("meiva-live")


@dataclass(frozen=True)
class _Services:
    permissions_helper_port: int = 51111
    permissions_helper_enabled: bool = True
    permissions_helper_spawn: bool = True


@pytest.mark.parametrize(
    ("is_macos", "enabled", "spawn", "expected"),
    [
        (False, True, True, "PosixProcSessionBackend"),
        (True, False, True, "PosixProcSessionBackend"),
        (True, True, False, "PosixProcSessionBackend"),
        (True, True, True, "HelperProcSessionBackend"),
    ],
)
def test_backend_route_matrix(
    is_macos: bool,
    enabled: bool,
    spawn: bool,
    expected: str,
    tmp_path: Path,
) -> None:
    from base.sessions import backend as session_backend

    services = _Services(permissions_helper_enabled=enabled, permissions_helper_spawn=spawn)
    backend = session_backend.get_backend(
        timers=SYSTEM_TIMERS, home=tmp_path, services=services, macos=is_macos
    )
    assert type(backend).__name__ == expected


def test_permissions_helper_spawn_defaults_off() -> None:
    from base.config import FIELD_INFOS, field_alias
    from base.config.domains.services.settings import ServiceSettings

    assert ServiceSettings.model_fields["permissions_helper_spawn"].default is False
    assert field_alias("permissions_helper_spawn") == "MEIVA_PERMISSIONS_HELPER_SPAWN"
    assert FIELD_INFOS["permissions_helper_spawn"].json_schema_extra == {
        "capability": "agent-runner",
        "restart_required": "",
        "writable": False,
        "sensitive": False,
        "scope": "host",
        "remote_writable": True,
    }


def _child_main() -> None:
    import time

    mode = sys.argv[1]
    if mode == "sleep":
        time.sleep(60)
    else:
        raise ValueError(f"unknown child mode {mode!r}")


if __name__ == "__main__":
    _child_main()
