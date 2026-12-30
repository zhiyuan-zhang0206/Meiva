"""Persistent shell sessions that preserve cwd, env, and background processes across calls."""

__all_for_meiva__ = ["capture", "kill", "list", "new", "renew", "send", "send_keys"]

import builtins
import contextlib
import os
import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from base.daemon.host_sdk import HostSDKClient
from base.daemon.pty.backend import PtySessionBackend
from base.daemon.pty.client import PtyClientConfig
from base.host.boundary.arguments import coerce_str, coerce_typed
from base.host.env.harness_binaries import meiva_python_env
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import PROCESS_RECIPES
from base.host.runtime_interpreter import runtime_venv
from base.paths import repo_root
from meiva.sdk_surface.context.process.agent_identity import local_workspace
from meiva.sdk_surface.operations.attachments import attachment_transport
from meiva.shell import session_env, session_plan
from meiva.shell.env_forwarding import cwd_is_inside_checkout
from meiva.shell.session_env import SessionHost
from meiva.shell.session_plan import validate_ttl

_HOST_CAPTURE_DEFAULT_LINES = 200


class HostShellSessions:
    def __init__(self, host_client: HostSDKClient) -> None:
        self._host_client = host_client

    def host_client(self) -> HostSDKClient:
        return self._host_client

    def workspace(self) -> Path:
        workspace = local_workspace()
        if workspace is None:
            raise RuntimeError("Shell sessions require an established local Agent workspace")
        return workspace

    @staticmethod
    def _backend(pty_socket: Path) -> PtySessionBackend:
        return PtySessionBackend(PtyClientConfig(socket_path=pty_socket), pty_socket.parent.parent)

    def _resolve(self, session_id: int) -> tuple[PtySessionBackend, str]:
        listed = self._host_client.list_shells()
        for row in listed.sessions:
            if row.session_id == session_id:
                backend = self._backend(listed.pty_socket)
                if not backend.has_session(row.pty_name):
                    raise ValueError(
                        f"session {session_id} is no longer running ({row.pty_name!r})"
                    )
                return backend, row.pty_name
        raise ValueError(f"session {session_id} is not this agent's")

    def create(
        self,
        name: str | None,
        *,
        cwd: Path,
        ttl: float,
        system: bool = False,
        host: SessionHost,
    ) -> tuple[int, str]:
        session_plan.validate_name(name)
        ttl = validate_ttl(ttl, system=system)
        identity = self._host_client.identity()
        env = session_env.session_environment(
            host,
            activate_venv=cwd_is_inside_checkout(cwd, host.checkout),
            agent_id=identity.agent,
        )
        allocated = self._host_client.allocate_shell(label=name, cwd=str(cwd), ttl_seconds=ttl)
        backend = self._backend(allocated.pty_socket)
        try:
            started = backend.new_session(allocated.pty_name, "", cwd, env=env)
        except Exception:
            with contextlib.suppress(OSError, RuntimeError):
                self._host_client.release_shell(allocated.session_id)
            raise
        if not started:
            with contextlib.suppress(OSError, RuntimeError):
                self._host_client.release_shell(allocated.session_id)
            raise RuntimeError(f"failed to create session {allocated.pty_name!r}")
        return allocated.session_id, allocated.pty_name

    def send(self, session_id: int, cmd: str, *, enter: bool = True) -> None:
        backend, target = self._resolve(session_id)
        backend.send(target, cmd)
        if enter:
            backend.send_keys(target, "Enter")

    def send_keys(self, session_id: int, *keys: str) -> None:
        backend, target = self._resolve(session_id)
        backend.send_keys(target, *keys)

    def capture(self, session_id: int, lines: int, *, scrollback: bool) -> str:
        backend, target = self._resolve(session_id)
        return backend.capture_pane(target, lines, scrollback=scrollback)

    def kill(self, session_id: int) -> None:
        listed = self._host_client.list_shells()
        target = next(
            (row.pty_name for row in listed.sessions if row.session_id == session_id), None
        )
        if target is None:
            raise ValueError(f"session {session_id} is not this agent's")
        backend = self._backend(listed.pty_socket)
        if backend.has_session(target):
            ok, _mode = backend.kill_session(target, graceful=False)
            if not ok:
                raise RuntimeError(f"failed to kill session {session_id}")
        self._host_client.release_shell(session_id)

    def kill_all(self) -> int:
        listed = self._host_client.list_shells()
        backend = self._backend(listed.pty_socket)
        count = 0
        for row in listed.sessions:
            with contextlib.suppress(RuntimeError):
                _ = backend.kill_session(row.pty_name, graceful=False)
            with contextlib.suppress(OSError, RuntimeError):
                self._host_client.release_shell(row.session_id)
            count += 1
        return count

    def renew(self, session_id: int, ttl: float) -> datetime:
        ttl = validate_ttl(ttl)
        _backend, _target = self._resolve(session_id)
        return self._host_client.renew_shell(session_id, ttl).expires_at

    def list(self) -> builtins.dict[int, str | None]:
        listed = self._host_client.list_shells()
        live = set(self._backend(listed.pty_socket).list_sessions())
        return {row.session_id: row.label for row in listed.sessions if row.pty_name in live}


def host_python_executable() -> str:
    return sys.executable


# meiva:note
# The checkout and the recipe's launch facts are the caller's contribution to a new shell.
def session_host(environ: Mapping[str, str]) -> SessionHost:
    checkout = repo_root()
    facts = PROCESS_RECIPES[ProcessKind.AGENT_SHELL].facts_from_environment(environ)
    facts.update(meiva_python_env(sys.executable))
    facts["VIRTUAL_ENV"] = str(runtime_venv(checkout=checkout))
    return SessionHost(checkout=checkout, launch_facts=facts, workspace=local_workspace())


# meiva:note
# Shell sessions are the agent host's: a process without the Node host SDK connection gets an explicit refusal, never a session of its own.
def host_sessions() -> HostShellSessions:
    host_client = attachment_transport.host_client()
    if host_client is None:
        raise RuntimeError(
            "Cannot use shell sessions: this process has no agent host connection. "
            "meiva.shell.sessions requires an agent run by the agent host, or a "
            "background script launched by one."
        )
    return HostShellSessions(host_client)


# meiva:note
# Allocate the next session id and create the shell session. Internal: `new()` and the background runs use it. `cwd` defaults to the agent's workspace derived from the local Agent identity.
def create_session(
    name: str | None = None,
    *,
    cwd: str | Path | None = None,
    ttl: float,
    system: bool = False,
) -> tuple[int, str]:
    session_plan.validate_name(name)
    ttl = validate_ttl(ttl, system=system)
    shell = host_sessions()
    return shell.create(
        name,
        cwd=shell.workspace() if cwd is None else Path(cwd),
        ttl=ttl,
        system=system,
        host=session_host(attachment_transport.host_process_environ()),
    )


def new(name: str, *, cwd: str | Path | None = None, ttl: float) -> int:
    """`name` is only a display label — a lowercase slug like `"dev-server"`;
    every operation takes the id.

    Args:
        cwd: starting directory; defaults to your tracked working directory
            (`meiva.cwd`).
        ttl: required hard lifetime in seconds from creation (max 86400, no
            idle renewal); a deadline-bound task belongs in `meiva.schedules`
            instead. Extend the deadline later, before it passes, with
            `renew(id, ttl=)`."""
    name = coerce_str(name, "name")
    resolved_cwd = coerce_str(cwd, "cwd", allow_none=True, allow_types=(os.PathLike,))
    ttl = coerce_typed(ttl, "ttl", (int, float))
    session_plan.validate_name(name)
    ttl = validate_ttl(ttl)
    shell = host_sessions()
    session_id, _ = shell.create(
        name,
        cwd=shell.workspace() if resolved_cwd is None else Path(resolved_cwd),
        ttl=ttl,
        host=session_host(attachment_transport.host_process_environ()),
    )
    return session_id


def send(session_id: int, cmd: str, *, enter: bool = True) -> None:
    """Send text asynchronously, without waiting for the command to finish.

    Set `enter=False` to type without submitting. Terminal applications may
    truncate long input. For long instructions, use the receiver's supported
    paste mode or send a short pointer to a file it can read."""
    session_id = coerce_typed(session_id, "session_id", int)
    cmd = coerce_str(cmd, "cmd")
    enter = coerce_typed(enter, "enter", bool)
    host_sessions().send(session_id, cmd, enter=enter)


def send_keys(session_id: int, *keys: str) -> None:
    """Send raw keys to a session without submitting a line. Each argument is
    one key: a single character, or a name like `C-c`, `Escape`, `Up`,
    `Enter`, `Space`, `PageUp`."""
    session_id = coerce_typed(session_id, "session_id", int)
    keys = tuple(coerce_str(key, "key") for key in keys)
    host_sessions().send_keys(session_id, *keys)


def capture(session_id: int, lines: int | None = None, *, scrollback: bool = True) -> str:
    """The session's most recent `lines` of output, including history that
    has scrolled past. Omit `lines` for the default of 200. Pass
    `scrollback=False` to get only the current visible screen instead —
    needed for full-screen programs that redraw in place (`lines` is
    ignored then)."""
    session_id = coerce_typed(session_id, "session_id", int)
    resolved_lines = None if lines is None else coerce_typed(lines, "lines", int)
    scrollback = coerce_typed(scrollback, "scrollback", bool)
    count = _HOST_CAPTURE_DEFAULT_LINES if resolved_lines is None else resolved_lines
    return host_sessions().capture(session_id, count, scrollback=scrollback)


def kill(session_id: int) -> None:
    session_id = coerce_typed(session_id, "session_id", int)
    host_sessions().kill(session_id)


# Not in __all_for_meiva__, so never rendered into the SDK docs: a prefix-scoped
# cleanup helper used by test fixtures. The agent exit path deliberately does
# NOT reap sessions — they outlive the turn (see services/agent_runner/agent_host/host.py); the agent
# itself kills sessions one by one via kill(session_id).
def kill_all() -> int:
    return host_sessions().kill_all()


def renew(session_id: int, *, ttl: float) -> datetime:
    """Move a live session's expiry to now + `ttl` seconds.

    Each renewal accepts at most 24 hours and replaces, rather than extends, the
    existing deadline. Only your own unexpired sessions can be renewed.
    Renewing a longer-lived session can shorten its expiry.

    Returns:
        The new expiry time."""
    session_id = coerce_typed(session_id, "session_id", int)
    ttl = validate_ttl(coerce_typed(ttl, "ttl", (int, float)))
    return host_sessions().renew(session_id, ttl)


def list() -> dict[int, str | None]:
    """Your sessions: id -> display name (None for unnamed)."""
    return host_sessions().list()
