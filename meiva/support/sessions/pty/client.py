# meiva:note
# Client of the pty-sessions service: what agent and schedule processes dial.
#
# One short connection per request over the service's unix socket, so an agent or
# agent host restarting simply dials again. It stays light (sockets and the
# closure's data types): it runs inside every process that touches a shell.
#
# Queries (`has_session`, `list_sessions`) read a service that is
# not running as "no sessions", which is true: its sessions ended with it.
# Mutating requests raise `ServiceUnavailableError` instead, after a bounded wait for a
# service that is still coming up (a start races its own clients). A service that runs but
# takes no connection is never read as absent: every request waits for it, then raises.

from __future__ import annotations

import base64
import errno
import math
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from base.host.boundary.fields import (
    int_field,
    optional_float_field,
    optional_list_field,
    str_field,
    typed_optional_int_field,
    typed_optional_str_field,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from meiva.support.sessions.pty import protocol
from meiva.support.sessions.pty.closure import Outcome
from meiva.support.sessions.pty.paths import CAPTURE_MAX_LINES, check_service_socket

# Long enough to cover the service's longest single-session op (a graceful kill
# waits up to its own bound before escalating); connecting stays instant.
REQUEST_TIMEOUT_S = 30.0


# meiva:note
# Where the client dials and how patiently; the wait default is the production value.
#
# `socket_path` is the service's unix socket (`meiva.support.sessions.pty.paths.service_socket_path`);
# `connect_wait_s` is how long a mutating request waits for a service that is not accepting yet.
@dataclass(frozen=True)
class PtyClientConfig:
    socket_path: Path
    connect_wait_s: float = 5.0

    # meiva:note
    # A wait `connect_attempts` refuses fails when the config is built, not on the first request.
    def __post_init__(self) -> None:
        connect_attempts(self.connect_wait_s)


_CONNECT_RETRY_S = 0.1


class ServiceUnavailableError(OSError):
    """The pty-sessions service did not answer: it is down, or wedged."""


class ServiceDownError(ServiceUnavailableError):
    """No pty-sessions service is listening: its socket is absent or refuses connections.

    Nothing can be alive in a service that is not there, which is what the queries
    below read it as.
    """


class ServiceError(RuntimeError):
    """The service refused or failed a request; `code` is its protocol code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SessionInfo:
    """One live session as `list` reports it."""

    name: str
    pid: int
    create_time: float
    starttime: int | None
    cmd: str
    cwd: str
    started_at: float
    initial_command: str | None = None


# meiva:note
# A shell-session kill verdict; survivors name only known observed leftovers.
@dataclass(frozen=True)
class KillVerdict:
    mode: str
    interrupted: bool
    survivors: tuple[int, ...] = ()


# meiva:note
# How many times a connect is tried for a wait of `wait_s` seconds: the first attempt, then one more
# per fixed retry pause that fits in the wait. A pause is the unit instead of a deadline because
# an attempt on a unix socket answers at once, so the pauses are the whole wait and no clock
# is read to decide when to stop.
def connect_attempts(wait_s: float) -> int:
    if not math.isfinite(wait_s) or wait_s < 0:
        raise ValueError(f"connect wait must be a non-negative number of seconds: {wait_s!r}")
    return 1 + math.ceil(wait_s / _CONNECT_RETRY_S)


# meiva:note
# The timeout is set before the connect: on Linux a connect without one waits for as long as the
# service's backlog is full.
def _dial(path: str, timeout_s: float) -> socket.socket:
    check_service_socket(Path(path))
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(timeout_s)
        conn.connect(path)
    except BaseException:
        conn.close()
        raise
    return conn


# meiva:note
# Whether a process still holds the socket at `path`. macOS refuses a connect to a full backlog
# with the same error as one to a socket file whose service died. A datagram socket tells them
# apart: it cannot connect to a stream socket, and the kernel says so only when there is one.
def _is_held(path: str) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
        return probe.connect_ex(path) == errno.EPROTOTYPE


# meiva:note
# A connection to the service, which gets `wait_s` to come up when it is down and `timeout_s` to
# make room when it runs but its backlog is full.
def _connect(socket_path: Path, *, wait_s: float, timeout_s: float) -> socket.socket:
    path = str(socket_path)
    attempts = 0
    while True:
        attempts += 1
        try:
            return _dial(path, timeout_s)
        except (FileNotFoundError, ConnectionRefusedError, BlockingIOError) as exc:
            if _is_held(path):
                if attempts >= connect_attempts(timeout_s):
                    raise ServiceUnavailableError(
                        f"the pty-sessions service at {path} took no connection for {timeout_s:g} s"
                    ) from exc
            elif attempts >= connect_attempts(wait_s):
                raise ServiceDownError(f"no pty-sessions service is listening at {path}") from exc
        time.sleep(_CONNECT_RETRY_S)


# meiva:note
# Send one request and return the response's data.
#
# `socket_path` names the service's socket (a read-only scan that must not create
# the home passes one it computed from an explicit run directory). `timeout` bounds each wait on
# a running service: for room in its backlog, for the send, for more of the answer.
#
# Raises:
#     ServiceDownError: no service listens (after waiting up to `wait` seconds for
#         one to accept).
#     ServiceUnavailableError: a service runs and did not answer.
#     ServiceError: the service refused or failed the request, or would not read one this long.
def request(
    method: str,
    *,
    socket_path: Path,
    timeout: float = REQUEST_TIMEOUT_S,
    wait: float = 0.0,
    **fields: object,
) -> dict[str, object]:
    return _exchange(method, fields, socket_path=socket_path, timeout=timeout, wait=wait)


def _exchange(
    method: str,
    fields: Mapping[str, object],
    *,
    socket_path: Path,
    timeout: float = REQUEST_TIMEOUT_S,
    wait: float = 0.0,
) -> dict[str, object]:
    req_id = 1
    message = protocol.encode({"id": req_id, "method": method, **fields})
    size = len(message) - 1  # the service does not count the newline
    if size > protocol.MAX_REQUEST_BYTES:
        raise ServiceError(
            protocol.BAD_REQUEST,
            f"the {method} request has {size} bytes; "
            f"the pty-sessions service reads at most {protocol.MAX_REQUEST_BYTES} bytes",
        )
    with _connect(socket_path, wait_s=wait, timeout_s=timeout) as conn:
        try:
            conn.sendall(message)
            line = protocol.read_line(conn, limit=1 << 30)
        except (TimeoutError, OSError, ValueError) as exc:
            raise ServiceUnavailableError(f"pty-sessions {method} got no answer: {exc}") from exc
    if line is None:
        raise ServiceUnavailableError(
            f"pty-sessions closed the connection without answering {method}"
        )
    try:
        response = protocol.decode_object(line)
    except (ValueError, TypeError) as exc:
        raise ServiceUnavailableError(f"pty-sessions returned a malformed response: {exc}") from exc
    if response.get("id") != req_id:
        raise ServiceUnavailableError(
            f"pty-sessions answered request {req_id} with id {response.get('id')!r}"
        )
    if not response.get("ok"):
        raise ServiceError(_error_code(response.get("code")), str(response.get("error")))
    data = response.get("data")
    return data if is_object_dict(data) else {}


def _error_code(code: object) -> int:
    if not code:
        return protocol.ERROR
    if isinstance(code, bool) or not isinstance(code, int):
        raise TypeError(f"error code is {type(code).__name__}, not int")
    return code


def _survivor_pids(data: Mapping[str, object]) -> tuple[int, ...]:
    if "survivors" not in data:
        return ()
    survivors = data["survivors"]
    if not is_object_list(survivors):
        raise TypeError(f"survivors is {type(survivors).__name__}, not a list")
    return tuple(_pid(pid) for pid in survivors)


def _pid(value: object) -> int:
    if not isinstance(value, int):
        raise TypeError(f"survivor pid is {type(value).__name__}, not int")
    return value


def _float_field(row: Mapping[str, object], key: str) -> float:
    value = optional_float_field(row, key)
    if value is None:
        raise TypeError(f"{key} is missing or not a number")
    return value


# meiva:note
# One row of a `list` answer. The service writes every key of `SessionInfo`; the nullable ones
# (`starttime`) are present as null, `initial_command` only when it was asked for.
def _session_info(row: object) -> SessionInfo:
    if not is_object_dict(row):
        raise TypeError("a listed session is not an object")
    return SessionInfo(
        name=str_field(row, "name"),
        pid=int_field(row, "pid"),
        create_time=_float_field(row, "create_time"),
        starttime=typed_optional_int_field(row, "starttime"),
        cmd=str_field(row, "cmd"),
        cwd=str_field(row, "cwd"),
        started_at=_float_field(row, "started_at"),
        initial_command=typed_optional_str_field(row, "initial_command"),
    )


def has_session(name: str, *, socket_path: Path) -> bool:
    try:
        return bool(request("has", socket_path=socket_path, name=name)["alive"])
    except ServiceDownError:
        return False


# meiva:note
# An absent service still answers queries as 'no sessions', so a consumer that acts on absence
# probes the service itself; only a service that is not listening answers unavailable.
def service_available(*, socket_path: Path) -> bool:
    try:
        _ = request("ping", socket_path=socket_path)
    except ServiceDownError:
        return False
    return True


def list_sessions(
    prefix: str = "", *, socket_path: Path, include_initial_command: bool = False
) -> list[SessionInfo]:
    """Every live session whose name starts with `prefix`, sorted by name."""
    try:
        fields: dict[str, object] = {"prefix": prefix}
        if include_initial_command:
            fields["include_initial_command"] = True
        answer = _exchange("list", fields, socket_path=socket_path)
    except ServiceDownError:
        return []
    rows = optional_list_field(answer, "sessions")
    if rows is None:
        raise TypeError("sessions is missing or not a list")
    return [_session_info(row) for row in rows]


def create_session(
    name: str, cwd: str, env: dict[str, str], cmd: str | None = None, *, config: PtyClientConfig
) -> bool:
    """Create the session; True when this call created it, False when it already lived.

    Raises:
        ServiceError: the service refused (its message names the reason).
        ServiceUnavailableError: no service answers.
    """
    fields: dict[str, object] = {"name": name, "cwd": cwd, "env": env}
    if cmd:
        fields["cmd"] = cmd
    return bool(
        _exchange("new", fields, socket_path=config.socket_path, wait=config.connect_wait_s)[
            "created"
        ]
    )


def send(name: str, data: bytes, *, socket_path: Path) -> None:
    request("send", socket_path=socket_path, name=name, data=base64.b64encode(data).decode("ascii"))


def capture(name: str, lines: int, *, scrollback: bool, socket_path: Path) -> str:
    if not 1 <= lines <= CAPTURE_MAX_LINES:
        raise ValueError(f"capture lines out of range: {lines}")
    return str(
        request("capture", socket_path=socket_path, name=name, lines=lines, scrollback=scrollback)[
            "text"
        ]
    )


def resize(name: str, cols: int, rows: int, *, socket_path: Path) -> None:
    request("resize", socket_path=socket_path, name=name, cols=cols, rows=rows)


def kill(name: str, *, graceful: bool, socket_path: Path) -> KillVerdict:
    """End the session and report whether it cut running work short (idempotent).

    Without a service there is no session to end: a noop, like killing an absent one.
    """
    try:
        data = request("kill", socket_path=socket_path, name=name, graceful=graceful)
    except ServiceDownError:
        return KillVerdict("noop", interrupted=False)
    return KillVerdict(
        str(data["mode"]),
        bool(data["interrupted"]),
        _survivor_pids(data),
    )


# meiva:note
# Close known shell sessions best effort; no descendant-absence proof.
def close_all(*, grace_s: float, kill_s: float, socket_path: Path) -> Outcome:
    data = request(
        "close_all",
        socket_path=socket_path,
        timeout=grace_s + 4 * kill_s + REQUEST_TIMEOUT_S,
        grace_s=grace_s,
        kill_s=kill_s,
    )
    return Outcome.from_wire(data)
