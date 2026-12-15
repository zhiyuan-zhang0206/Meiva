"""Persistent shell sessions that preserve cwd, env, and background processes across calls."""

__all_for_meiva__ = ["capture", "kill", "list", "new", "renew", "send", "send_keys"]

import builtins
import contextlib
import os
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

from base.agents.context.clients import DatabaseHandle
from base.agents.incarnation.host_sdk import HostSDKClient
from base.cluster import session_name
from base.host.env.harness_binaries import meiva_python_env, with_git_shim
from base.log import logger
from base.paths import repo_root
from base.sessions.backend import PtySessionBackend, get_shell_backend
from base.sessions.env_forwarding import cwd_is_inside_checkout, forward_env_dict
from base.sessions.pty.client import PtyClientConfig
from base.telemetry.delivery.pipeline import EventPipeline
from meiva.files import agent_workspace
from meiva.sdk_surface import attachment_transport
from meiva.sdk_surface.validation import coerce_str, coerce_typed
from meiva.shell import session_env, session_plan
from meiva.shell.session_env import SessionHost
from meiva.shell.session_plan import validate_ttl

_HOST_CAPTURE_DEFAULT_LINES = 200


# meiva:note
# One agent's persistent shell sessions on a backend and a database. The module functions below are the SDK entries: each reads this process's agent identity once (`shell_sessions()`) and calls the matching method here, whose every dependency is a constructor or call argument, so a test builds one over the real pty-sessions backend and a throwaway database.
class ShellSessions:
    def __init__(
        self,
        *,
        backend: PtySessionBackend,
        database: DatabaseHandle,
        agent_id: int,
        producer: Callable[[], EventPipeline] | None = None,
        on_activity_change: Callable[[], None] | None = None,
    ) -> None:
        self._backend = backend
        self._database = database
        self._agent_id = agent_id
        self._producer = producer
        self._on_activity_change = on_activity_change

    def _notify_activity_change(self) -> None:
        if self._on_activity_change is None:
            return
        try:
            self._on_activity_change()
        except Exception:
            logger.opt(exception=True).warning(
                "shell activity sync failed for agent {}; roster updates on next host sync",
                self._agent_id,
            )

    @property
    def agent_id(self) -> int:
        return self._agent_id

    @property
    def backend(self) -> PtySessionBackend:
        return self._backend

    # meiva:note
    # Every shell session of this agent, background jobs included, is named `meiva-agent-<agent_id>-shell-<session_id>[-<name>]`; kill_all and `list` filter on this prefix.
    def shell_prefix(self) -> str:
        return f"{session_name(f'agent-{self._agent_id}')}-shell-"

    def _names(self) -> builtins.list[str]:
        return self._backend.list_sessions()

    def resolve(self, session_id: int) -> str:
        return session_plan.match_session(self._names(), self.shell_prefix(), session_id)

    # meiva:note
    # `ttl` is required: user ruling 2026-08-27 made shell TTL mandatory (the idle-shell-reminder daemon is gone and TTL is the only reclamation mechanism). Every caller records its deadline in `agent_shell_ttls`. The cap is applied here, at the write point, so every caller is bound by it. PTY creation and its TTL insert run behind one `agents_meta` row lock: a terminal transition waits for both or rejects the allocation. The counter still advances when a PTY start or TTL write fails, so stale numeric handles never name a later session; a post-start TTL error also disposes of the otherwise-unreapable PTY.
    def create(
        self,
        name: str | None,
        *,
        cwd: Path,
        ttl: float,
        system: bool = False,
        env_overrides: dict[str, str] | None = None,
        host: SessionHost,
    ) -> tuple[int, str]:
        from meiva.shell import ttl_store

        session_plan.validate_name(name)
        ttl = validate_ttl(ttl, system=system)
        env = session_env.session_environment(
            host,
            activate_venv=cwd_is_inside_checkout(cwd, host.checkout),
            agent_id=self._agent_id,
            overrides=env_overrides,
        )

        def start(session_id: int) -> str:
            full = session_plan.session_full_name(self.shell_prefix(), session_id, name)
            if not self._backend.new_session(full, "", cwd, env=env):
                raise RuntimeError(f"failed to create session {full!r}")
            return full

        def dispose(full: str) -> None:
            try:
                self._backend.kill_session(full, graceful=False)
            except Exception:
                logger.opt(exception=True).warning(
                    "disposing of untracked session {!r} after its TTL record failed also failed; "
                    "the session stays live",
                    full,
                )

        created = ttl_store.create_ttl_fenced(
            self._database, self._agent_id, ttl, start=start, dispose=dispose
        )
        self._notify_activity_change()
        return created

    # meiva:note
    # Text and Enter go in separate writes: a combined write races TUI programs (Claude Code, Codex) that are still processing the typed text when Enter arrives.
    def send(self, session_id: int, cmd: str, *, enter: bool = True) -> None:
        target = self.resolve(session_id)
        self._backend.send(target, cmd)
        if enter:
            self._backend.send_keys(target, "Enter")

    def send_keys(self, session_id: int, *keys: str) -> None:
        self._backend.send_keys(self.resolve(session_id), *keys)

    def capture(self, session_id: int, lines: int, *, scrollback: bool) -> str:
        name = self.resolve(session_id)
        return self._backend.capture_pane(name, lines, scrollback=scrollback)

    def kill(self, session_id: int) -> None:
        ok, _mode = self._backend.kill_session(self.resolve(session_id), graceful=False)
        if not ok:
            raise RuntimeError(f"failed to kill session {session_id}")
        self._notify_activity_change()

    def kill_all(self) -> int:
        names = session_plan.own_names(self._names(), self.shell_prefix())
        for name in names:
            with contextlib.suppress(RuntimeError):
                self._backend.kill_session(name, graceful=False)
        if names:
            self._notify_activity_change()
        return len(names)

    # meiva:note
    # Emit the pair that the TTL store committed under the session lock, even
    # when an internal retry reads that pair back from the receipt.
    def renew(self, session_id: int, ttl: float) -> datetime:
        from base import telemetry
        from meiva.shell import ttl_store

        ttl = validate_ttl(ttl)
        _ = self.resolve(session_id)
        renewal = ttl_store.apply_renewal(self._database, self._agent_id, session_id, ttl)
        telemetry.emit(
            "telemetry",
            "shell_ttl_renewed",
            level="info",
            agent_id=self._agent_id,
            attributes={
                "session_id": session_id,
                "ttl_s": round(ttl),
                "prev_expires_at": renewal.previous_expiry.isoformat(),
                "new_expires_at": renewal.expiry.isoformat(),
            },
            producer=self._producer,
        )
        return renewal.expiry

    def list(self) -> builtins.dict[int, str | None]:
        return session_plan.session_table(self._names(), self.shell_prefix())


class HostShellSessions:
    def __init__(self, host_client: HostSDKClient) -> None:
        self._host_client = host_client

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
        env_overrides: dict[str, str] | None = None,
        host: SessionHost,
    ) -> tuple[int, str]:
        session_plan.validate_name(name)
        ttl = validate_ttl(ttl, system=system)
        identity = self._host_client.identity()
        allocated = self._host_client.allocate_shell(label=name, cwd=str(cwd), ttl_seconds=ttl)
        env = session_env.session_environment(
            host,
            activate_venv=cwd_is_inside_checkout(cwd, host.checkout),
            agent_id=identity.alias or 0,
            overrides=env_overrides,
        )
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
# The environment this process's bound context carries: the mapping its composition root read once
# at its entry (`MeivaContext.require_environ()`), never a second read of `os.environ` here. A
# session created in this process forwards exactly this, and a test drives it the way it drives
# the clock or the home.
def process_environ() -> Mapping[str, str]:
    from meiva.sdk_surface import process_context

    return process_context.current_context().require_environ()


# meiva:note
# The machine facts a new session starts from, read once per creation: this checkout and the environment the session forwards, handed in by the caller.
def session_host(environ: Mapping[str, str]) -> SessionHost:
    forwarded = forward_env_dict(environ, activate_venv=True)
    return SessionHost(
        checkout=repo_root(),
        forwarded={
            **forwarded,
            "PATH": with_git_shim(forwarded.get("PATH")),
            **meiva_python_env(sys.executable),
        },
    )


# meiva:note
# The sessions of one agent on this process's session backend and cluster database (the same SDK root as `database()` and `bus()`). The backend is the pty-sessions service; `get_shell_backend` answers its client typed as the abstract backend, and the shell operations live on the concrete one.
def open_sessions(agent_id: int) -> ShellSessions:
    from meiva.sdk_surface import process_context
    from meiva.sdk_surface.settings import database

    ctx = process_context.current_context()
    backend = get_shell_backend(home=ctx.require_meiva_home())
    if not isinstance(backend, PtySessionBackend):
        raise TypeError(f"shell sessions require PtySessionBackend, got {type(backend).__name__}")
    on_activity_change: Callable[[], None] | None = None
    if ctx.machine is not None and (ctx.bus is not None or ctx.bus_factory is not None):
        machine = ctx.machine

        def _publish_activity() -> None:
            from base.agents.observation.shell_counts import (
                count_agent_shell_names,
                write_shell_counts_sync,
            )
            from base.events.live.announce import publish_agent_updated_sync

            prefix = session_name("")
            counts = count_agent_shell_names(backend.list_sessions(prefix), prefix=prefix)
            bus = ctx.require_bus()
            _ = write_shell_counts_sync(bus, machine.name(), counts)
            publish_agent_updated_sync(bus, agent_id)

        on_activity_change = _publish_activity
    return ShellSessions(
        backend=backend,
        database=database(),
        agent_id=agent_id,
        producer=ctx.clients.event_producer(),
        on_activity_change=on_activity_change,
    )


# meiva:note
# Raises RuntimeError when this process has no agent identity: shell sessions are an agent's, so a standalone script that imports meiva gets an explicit refusal, never another agent's or a global's sessions.
def shell_sessions() -> ShellSessions:
    from meiva.sdk_surface import agent_identity

    agent_id = agent_identity.agent_id()
    if agent_id is None:
        raise RuntimeError(
            "Cannot use shell sessions: this process has no agent identity. "
            "meiva.shell.sessions requires an agent process or a background "
            "script launched by one (which derives the identity from "
            "MEIVA_AGENT_ID). Running a standalone script that imports meiva "
            "does not set an agent identity."
        )
    return open_sessions(agent_id)


def default_cwd(agent_id: int) -> Path:
    from meiva.sdk_surface import process_context

    if process_context.in_exec_turn():
        from meiva.files import cwd as _cwd

        return _cwd.get()
    return agent_workspace(agent_id)


# meiva:note
# Allocate the next session id and create the shell session. Internal: `new()` and the background runs use it. `cwd` defaults to the agent's tracked working directory or workspace, the same base `meiva.shell.run` uses.
def create_session(
    name: str | None = None,
    *,
    cwd: str | Path | None = None,
    ttl: float,
    system: bool = False,
    env_overrides: dict[str, str] | None = None,
) -> tuple[int, str]:
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        start = Path(cwd) if cwd is not None else host_client.identity().workspace
        return HostShellSessions(host_client).create(
            name,
            cwd=start,
            ttl=ttl,
            system=system,
            env_overrides=env_overrides,
            host=session_host(attachment_transport.host_process_environ()),
        )
    shell = shell_sessions()
    start = Path(cwd) if cwd is not None else default_cwd(shell.agent_id)
    return shell.create(
        name,
        cwd=start,
        ttl=ttl,
        system=system,
        env_overrides=env_overrides,
        host=session_host(process_environ()),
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
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        start = host_client.identity().workspace if resolved_cwd is None else Path(resolved_cwd)
        session_id, _ = HostShellSessions(host_client).create(
            name,
            cwd=start,
            ttl=ttl,
            host=session_host(attachment_transport.host_process_environ()),
        )
        return session_id
    shell = shell_sessions()
    start = default_cwd(shell.agent_id) if resolved_cwd is None else Path(resolved_cwd)
    session_id, _ = shell.create(
        name,
        cwd=start,
        ttl=ttl,
        host=session_host(process_environ()),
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
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        HostShellSessions(host_client).send(session_id, cmd, enter=enter)
        return
    shell_sessions().send(session_id, cmd, enter=enter)


def send_keys(session_id: int, *keys: str) -> None:
    """Send raw keys to a session without submitting a line. Each argument is
    one key: a single character, or a name like `C-c`, `Escape`, `Up`,
    `Enter`, `Space`, `PageUp`."""
    session_id = coerce_typed(session_id, "session_id", int)
    keys = tuple(coerce_str(key, "key") for key in keys)
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        HostShellSessions(host_client).send_keys(session_id, *keys)
        return
    shell_sessions().send_keys(session_id, *keys)


def capture(session_id: int, lines: int | None = None, *, scrollback: bool = True) -> str:
    """The session's most recent `lines` of output, including history that
    has scrolled past. Omit `lines` for the configured default
    (``display.shell_capture_default_lines``, 200 out of the box). Pass
    `scrollback=False` to get only the current visible screen instead —
    needed for full-screen programs that redraw in place (`lines` is
    ignored then)."""
    session_id = coerce_typed(session_id, "session_id", int)
    resolved_lines = None if lines is None else coerce_typed(lines, "lines", int)
    scrollback = coerce_typed(scrollback, "scrollback", bool)
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        count = _HOST_CAPTURE_DEFAULT_LINES if resolved_lines is None else resolved_lines
        return HostShellSessions(host_client).capture(session_id, count, scrollback=scrollback)
    from meiva.sdk_surface.settings import config_authority

    sessions = shell_sessions()
    if resolved_lines is None:
        resolved_lines = config_authority().service_field_value("shell_capture_default_lines")
    return sessions.capture(session_id, resolved_lines, scrollback=scrollback)


def kill(session_id: int) -> None:
    session_id = coerce_typed(session_id, "session_id", int)
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        HostShellSessions(host_client).kill(session_id)
        return
    shell_sessions().kill(session_id)


# Not in __all_for_meiva__, so never rendered into the SDK docs: a prefix-scoped
# cleanup helper used by test fixtures. The agent exit path deliberately does
# NOT reap sessions — they outlive the turn (see services/agent_runner/agent_host/host.py); the agent
# itself kills sessions one by one via kill(session_id).
def kill_all() -> int:
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        return HostShellSessions(host_client).kill_all()
    return shell_sessions().kill_all()


def renew(session_id: int, *, ttl: float) -> datetime:
    """Move a live session's expiry to now + `ttl` seconds.

    Each renewal accepts at most 24 hours and replaces, rather than extends, the
    existing deadline. Only your own unexpired sessions can be renewed.
    Renewing a longer-lived session can shorten its expiry.

    Returns:
        The new expiry time."""
    session_id = coerce_typed(session_id, "session_id", int)
    ttl = validate_ttl(coerce_typed(ttl, "ttl", (int, float)))
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        return HostShellSessions(host_client).renew(session_id, ttl)
    return shell_sessions().renew(session_id, ttl)


def list() -> dict[int, str | None]:
    """Your sessions: id -> display name (None for unnamed)."""
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        return HostShellSessions(host_client).list()
    return shell_sessions().list()
