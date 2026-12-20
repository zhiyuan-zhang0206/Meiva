"""macOS process sessions spawned directly by the permissions helper.

The helper owns a small durable child table beside its socket
(``<socket>.children.json``): each entry is the session name plus the child's
PID and kernel start time. A restarted helper adopts only entries whose process
still has that exact identity, so ``spawn`` reuses the live child instead of
duplicating it, and ``session_has`` / ``session_list`` / ``signal`` agree with
it. The ordinary ``SessionRecord`` files under ``$MEIVA_HOME/run/sessions``
remain this side's durable registry; the record stores the create time the
helper reported for the spawn, so both sides apply the same PID + start-time
identity.
"""

from __future__ import annotations

import contextlib
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import psutil

from base.clock import Timers
from base.host.env.port_table import FIXED_PORTS
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.host.permissions_helper.client import (
    HelperFactory,
    PermissionsHelperClient,
)
from base.host.system.hostport import process_account
from base.log import logger
from base.native_process.kernel_identity import pid_starttime_ticks
from base.native_process.os_platform import Platform, is_macos
from base.native_process.ownership import stable_create_time
from base.paths import logs_path, permissions_helper_socket, run_dir
from base.sessions.protocol import SessionBackend
from base.sessions.record import SessionRecord

_GONE = (psutil.NoSuchProcess, psutil.AccessDenied, OSError)
_KILL_POLL_S = 0.05
_KILL_CONFIRM_TIMEOUT_S = 5.0


def _sessions_dir(home: Path) -> Path:
    directory = run_dir(home) / "sessions"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _record_path(name: str, home: Path) -> Path:
    return _sessions_dir(home) / f"{name}.json"


def _read_record(name: str, home: Path) -> SessionRecord | None:
    return SessionRecord.read(_record_path(name, home))


def session_log_path(name: str, *, home: Path) -> Path:
    """The combined stdout/stderr log for a helper-spawned session."""
    return logs_path(home) / f"{name}.out.log"


def _process_is_live(process: psutil.Process) -> bool:
    """Whether a process can still run; an unreaped zombie is already dead."""
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


@dataclass(frozen=True)
class ProcessObservation:
    """One process-table read: liveness and the identity values a record checks."""

    live: bool
    create_time: float
    starttime: int | None


ProcessReader = Callable[[int], ProcessObservation]


def read_process_table(pid: int) -> ProcessObservation:
    """Read `pid` from the live process table; raises when it is gone or unreadable."""
    try:
        process = psutil.Process(pid)
        return ProcessObservation(
            live=_process_is_live(process),
            create_time=stable_create_time(process, macos=is_macos()),
            starttime=pid_starttime_ticks(pid),
        )
    except psutil.NoSuchProcess as exc:
        raise ProcessLookupError(pid) from exc
    except psutil.AccessDenied as exc:
        raise PermissionError(pid) from exc


def record_matches_process(record: SessionRecord, observation: ProcessObservation) -> bool:
    """Whether the observed live process is the one `record` names by PID + start time."""
    if not observation.live:
        return False
    if record.starttime is not None:
        return observation.starttime == record.starttime
    return record.create_time >= 0 and observation.create_time == record.create_time


def record_is_live(record: SessionRecord, *, read: ProcessReader) -> bool:
    """Whether the process recorded by `record` is still live with the same identity."""
    try:
        observation = read(record.pid)
    except OSError:
        return False
    return record_matches_process(record, observation)


def record_reap_verdict(record: SessionRecord, *, read: ProcessReader) -> tuple[bool, str]:
    """Whether a failed identity check proves the record can be discarded."""
    try:
        observation = read(record.pid)
    except ProcessLookupError:
        return True, "pid is gone"
    except OSError:
        return False, "pid could not be inspected"
    if not observation.live:
        return True, "pid is no longer running"
    if record_matches_process(record, observation):
        return False, "process is still live"
    if record.starttime is not None and observation.starttime is None:
        return False, "live pid did not satisfy the identity check"
    return True, "pid was reused by another process"


# meiva:note
# The fields of the services configuration that decide how the permissions helper is used. The
# composition root hands in its `HelperSettings` (or anything shaped like it); nothing here reads
# the process-global environment.
class HelperServices(Protocol):
    @property
    def permissions_helper_port(self) -> int: ...
    @property
    def permissions_helper_enabled(self) -> bool: ...
    @property
    def permissions_helper_spawn(self) -> bool: ...


@dataclass(frozen=True)
class HelperSettings:
    """The owning defaults for helper-backed session children."""

    permissions_helper_port: int = FIXED_PORTS["permissions_helper"]
    permissions_helper_enabled: bool = True
    permissions_helper_spawn: bool = False


def helper_spawn_configured(services: HelperServices) -> bool:
    return bool(services.permissions_helper_enabled and services.permissions_helper_spawn)


# meiva:note
# The client for this cluster's permissions helper: the composition root's one way to reach it. The socket is keyed by the cluster's helper `port` and sits under `home`.
def helper_client(*, home: Path, port: int) -> PermissionsHelperClient:
    return PermissionsHelperClient(permissions_helper_socket(home, port))


def helper_for(platform: Platform, *, home: Path, port: Callable[[], int]) -> HelperFactory | None:
    """The permissions-helper factory a platform runs with, or None where it has no helper.

    macOS service ancestry is mandatory there, so darwin always gets the real factory: no
    setting, environment variable or flag turns it off. Linux has no helper and gets None. The
    composition root calls this once; None means only "this platform has no helper" and is never
    a way to opt out of one. `port` names the cluster's helper port and is called each time the
    factory builds a client, so a root that has not read its configuration yet reads it only when
    a macOS code path asks for a client."""
    if platform.system == "darwin":
        return lambda: helper_client(home=home, port=port())
    if platform.system == "linux":
        return None
    raise ValueError(f"no permissions-helper decision for platform {platform.system!r}")


@dataclass(frozen=True)
class HelperSpawn:
    """The helper's answer for one named spawn: the child PID and its kernel start time."""

    pid: int
    create_time: float


def spawn_via_helper(
    client: PermissionsHelperClient,
    name: str,
    argv: list[str],
    cwd: Path,
    *,
    env: dict[str, str],
    stdout: Path,
    stderr: Path,
) -> HelperSpawn:
    """Ask the permissions helper to spawn one named direct child.

    Failure is deliberately loud. Falling back to ``base.native_process.reparent`` would
    launch successfully with the wrong TCC responsibility identity.
    """
    try:
        result = client.spawn_process(
            name,
            argv,
            env,
            str(cwd),
            str(stdout),
            str(stderr),
        )
    except (RuntimeError, OSError) as exc:
        raise RuntimeError(
            f"permissions helper is down or refused spawn for session {name!r}; "
            "run `meiva permissions status` and inspect the permissions helper log "
            f"before retrying: {exc}"
        ) from exc
    return HelperSpawn(pid=result["pid"], create_time=float(result["create_time"]))


def _wait_until_dead(
    record: SessionRecord, timeout: float, timers: Timers, read: ProcessReader
) -> bool:
    """Wait at most ``timeout`` for the recorded process identity to stop."""
    if not record_is_live(record, read=read):
        return True
    deadline = timers.monotonic() + timeout
    while timers.monotonic() < deadline:
        timers.sleep(_KILL_POLL_S)
        if not record_is_live(record, read=read):
            return True
    return not record_is_live(record, read=read)


class HelperProcSessionBackend(SessionBackend):
    """Named sessions whose processes are direct children of the macOS helper."""

    def __init__(
        self,
        client_factory: HelperFactory,
        timers: Timers,
        home: Path,
        *,
        process_reader: ProcessReader,
    ) -> None:
        # A factory, not a client: only a spawn dials the helper, and a process that merely
        # lists sessions (the gateway) must not read the helper port to build one.
        self._client_factory = client_factory
        self._timers = timers
        self._home = home
        self._process_reader = process_reader

    def has_session(self, name: str) -> bool:
        record = _read_record(name, self._home)
        return record is not None and record_is_live(record, read=self._process_reader)

    def new_session(
        self,
        name: str,
        cmd: str | list[str],
        cwd: Path,
        *,
        env: dict[str, str],
        login_shell: bool = True,
        exec_cmd: bool = True,
        stderr_append: Path | None = None,
    ) -> bool:
        """Spawn a session through the helper and persist its process identity."""
        if self.has_session(name):
            return True

        if isinstance(cmd, str):
            if login_shell:
                from base.sessions.env_forwarding import exec_into, venv_activation_prefix

                body = exec_into(cmd) if exec_cmd else cmd
                inner = f"cd {cwd.as_posix()} && {venv_activation_prefix()}{body}"
                argv = ["/bin/bash", "-lc", inner]
            else:
                argv = ["/bin/sh", "-c", cmd]
            command_text = cmd
        else:
            argv = list(cmd)
            command_text = " ".join(cmd)

        stdout_path = session_log_path(name, home=self._home)
        stderr_path = stderr_append if stderr_append is not None else stdout_path
        logs_path(self._home).mkdir(parents=True, exist_ok=True)
        _, _, user_home = process_account()
        child_environ = process_environment(
            ProcessKind.HELPER_CHILD,
            environ=env,
            homes=ProcessHomes.from_environment(env, user_home=user_home),
        )
        spawned = spawn_via_helper(
            self._client_factory(),
            name,
            argv,
            cwd,
            env=child_environ,
            stdout=stdout_path,
            stderr=stderr_path,
        )

        try:
            proc = psutil.Process(spawned.pid)
            started_at = proc.create_time()
            same_birth = stable_create_time(proc, macos=is_macos()) == spawned.create_time
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            started_at = 0.0
            same_birth = False
        starttime = pid_starttime_ticks(spawned.pid) if same_birth else None
        SessionRecord(
            pid=spawned.pid,
            create_time=spawned.create_time,
            cmd=command_text,
            cwd=str(cwd),
            started_at=started_at,
            starttime=starttime,
        ).write(_record_path(name, self._home))
        return True

    def kill_session(
        self,
        name: str,
        *,
        graceful: bool = False,
        timeout: float = 15.0,
        expected: bool = False,
    ) -> tuple[bool, str]:
        """Signal the recorded pid and forget it only after confirmed death."""
        del expected
        record = _read_record(name, self._home)
        if record is None:
            return True, "noop"
        if not record_is_live(record, read=self._process_reader):
            _record_path(name, self._home).unlink(missing_ok=True)
            return True, "noop"

        ended_gracefully = False
        if graceful:
            with contextlib.suppress(*_GONE):
                os.kill(record.pid, signal.SIGTERM)
            ended_gracefully = _wait_until_dead(record, timeout, self._timers, self._process_reader)
        if not ended_gracefully:
            with contextlib.suppress(*_GONE):
                os.kill(record.pid, signal.SIGKILL)
        mode = "graceful" if ended_gracefully else "forced"

        if not ended_gracefully and not _wait_until_dead(
            record, _KILL_CONFIRM_TIMEOUT_S, self._timers, self._process_reader
        ):
            logger.error(
                "helperproc kill {name}: pid {pid} is still running after the kill — leaving "
                "its session record in place so the survivor stays visible",
                name=name,
                pid=record.pid,
            )
            return False, mode
        _record_path(name, self._home).unlink(missing_ok=True)
        return True, mode

    def graceful_signal(self, name: str, *, expected: SessionRecord | None = None) -> bool:
        record = _read_record(name, self._home)
        if record is None or (expected is not None and record != expected):
            return False
        if not record_is_live(record, read=self._process_reader):
            return False
        with contextlib.suppress(*_GONE):
            if expected is not None and _read_record(name, self._home) != expected:
                return False
            os.kill(record.pid, signal.SIGTERM)
            return True
        return False

    def list_sessions(self, prefix: str = "") -> list[str]:
        live: list[str] = []
        for record_file in _sessions_dir(self._home).glob("*.json"):
            name = record_file.stem
            if prefix and not name.startswith(prefix):
                continue
            record = SessionRecord.read(record_file)
            if record is None:
                record_file.unlink(missing_ok=True)
            elif record_is_live(record, read=self._process_reader):
                live.append(name)
            else:
                reapable, reason = record_reap_verdict(record, read=self._process_reader)
                if not reapable:
                    logger.warning(
                        "helperproc retaining live session record {name}: {reason}",
                        name=name,
                        reason=reason,
                    )
                    continue
                record_file.unlink(missing_ok=True)
        return sorted(live)

    def session_started_at(self, name: str) -> float | None:
        record = _read_record(name, self._home)
        if record is None or not record_is_live(record, read=self._process_reader):
            return None
        return record.started_at

    def session_started_ats(self, names: list[str]) -> dict[str, float | None]:
        return {name: self.session_started_at(name) for name in names}

    def session_log_path(self, name: str) -> Path | None:
        return session_log_path(name, home=self._home)
