"""Per-machine shared computer-use MCP service.

Serializes desktop actions through `PermissionsHelper.app` (`helper_client`) with
physical-pixel Retina scaling, Vision OCR (`find_text`, `click_text`, `snapshot`),
screen ownership leases (`session.py`), and auditing (PostgreSQL or local `0600`
SQLite `<home>/state/computer-audit.sqlite3` in PG-free `--home` mode).

Run: `.venv/bin/python -m services.desktop.computer.mcp_daemon [--home <node-home>]`
"""

from __future__ import annotations

import argparse
import asyncio
import faulthandler
import json
import os
import random
import signal
import socket
import sys
import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter

from base.clock import SYSTEM_TIMERS, Clock, Timers
from base.clock.configuration import clock_config_from_boot
from base.cluster.dataplane.direct_url import ClusterDirectUrl
from base.cluster.machine import GatewayAccess, MachineNameMissing
from base.cluster.machine.boot import gateway_access_from_boot
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import CONFIG_FETCH_ENV, ConfigBoot, settings
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.host.boundary.json_values import is_object_dict
from base.host.env.agent_env import MEIVA_HOME_ENV
from base.host.exit_codes import hard_exit
from base.host.permissions_helper.client import PermissionsHelperError
from base.host.remote_hosts import (
    RemoteHostConfig,
    RemoteHostConfigError,
    ResolvedTarget,
    TargetResolutionError,
)
from base.host.system.hostport import Host
from base.host.system.probes import permissions_helper_incapability
from base.log import logger
from base.native_process.code_version import CodeVersion
from base.native_process.loaded_commit import LoadedCommit
from base.paths import computer_mcp_socket, ensure_mcp_socket_parent, meiva_home
from base.sessions.helperproc import helper_client
from base.telemetry import build_pipeline
from base.telemetry.process_logging import init_gateway_process
from services.desktop.remote import ClusterToolCaller, RemoteTransportRouter

from . import session
from .config import (
    NO_LOCAL_DESKTOP_ERR,
    ComputerUseConfig,
    DaemonSettingsLike,
    beat_interval_s,
    effective_stall_s,
    from_daemon_settings,
    loop_is_silent,
)
from .execute import TOOLS, DesktopHelper, mcp_result, priority
from .protocol import Response, WireRequest, ping_response
from .screen import snapshot_stamp
from .sqlite_audit import SqliteAuditStore, audit_db_path
from .task_sessions import TaskSessionTracker

# A snapshot PNG can be multi-MB on one line; lift the stream buffer cap well
# above StreamReader's 64KiB default (same limit as the browser daemon).
LINE_LIMIT = 64 * 1024 * 1024


def computer_use_config(daemon_settings: DaemonSettingsLike | None = None) -> ComputerUseConfig:
    """The composition root: the one place this package reads `settings`."""
    return from_daemon_settings(settings.daemon if daemon_settings is None else daemon_settings)


# Loop-liveness watchdog: dumps thread stacks and exits(1) if the event loop stalls.
_WATCHDOG_BEAT_S = 15.0  # loop-side re-beat interval
_WATCHDOG_CHECK_S = 5.0  # watchdog-thread check interval


# meiva:note
# Dump every stack and exit once the event loop has not beaten for `stall_s`.
#
# The only beat source is the loop's own tick callback, so a blocked loop stops beating
# while a live loop keeps the watchdog silent no matter how long a *caller* waits. The exit
# is `dump_and_exit`, which ends the process, so a stall never returns to the caller.
class LoopWatchdog(threading.Thread):
    def __init__(self, stall_s: float, *, check_s: float, timers: Timers) -> None:
        super().__init__(name="computer-mcp-loop-watchdog", daemon=True)
        self._stall_s = stall_s
        self._check_s = check_s
        self._timers = timers
        self._beat = timers.monotonic()
        self._stopped = threading.Event()

    def beat(self) -> None:
        """Prove the loop is alive (called from the loop's tick callback)."""
        self._beat = self._timers.monotonic()

    def stale_for(self) -> float:
        """Seconds since the last beat."""
        return self._timers.monotonic() - self._beat

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    def stop(self) -> None:
        self._stopped.set()

    def run(self) -> None:
        while not self._stopped.wait(self._check_s):
            if loop_is_silent(
                now=self._timers.monotonic(), last_beat=self._beat, stall_s=self._stall_s
            ):
                dump_and_exit(f"run loop silent for over {self._stall_s}s")
                return


def dump_and_exit(reason: str) -> None:
    """The last resort of every bound in this module: dump every thread's
    stack, then exit for a supervisor restart.

    Anything that reaches here passed its configured bound while the unit was
    still not serving; the only exit left that the supervisor can act on is a
    dead process. Raw stderr writes, not logging: the log path may be what is
    blocked. The supervisor captures stderr into the unit's output.log, so
    the dump — the forensics the 2026-10-04 wedge lacked — survives the exit.
    `reason` names the bound that tripped, so the first line of the dump
    already says which one it was.
    """
    try:
        sys.stderr.write(
            f"[computer-mcp] {reason} — thread stacks follow; exiting for a supervisor restart\n"
        )
        sys.stderr.flush()
        faulthandler.dump_traceback(all_threads=True)
    finally:
        os._exit(1)


# meiva:note
# Start the loop-liveness watchdog and keep it beating from `loop`.
#
# Returns the watchdog so the shutdown path can stop it. The re-beat cadence stays well
# inside the window (`beat_s` shrunk to a third of it when the configured window is small),
# so an operator tuning the window down cannot trip a healthy loop; a tiny window is floored
# so a misconfiguration cannot restart-loop the daemon.
def guard_loop_liveness(
    loop: asyncio.AbstractEventLoop,
    stall_s: float,
    *,
    timers: Timers,
    beat_s: float = _WATCHDOG_BEAT_S,
    check_s: float = _WATCHDOG_CHECK_S,
) -> LoopWatchdog:
    stall_s = effective_stall_s(stall_s)
    watchdog = LoopWatchdog(stall_s, check_s=check_s, timers=timers)
    watchdog.start()
    beat_interval = beat_interval_s(beat_s, stall_s)

    def tick() -> None:
        if watchdog.stopped:
            return
        watchdog.beat()
        loop.call_later(beat_interval, tick)

    tick()
    return watchdog


async def bounded_cleanup(
    server: asyncio.AbstractServer, clients: set[asyncio.Task[None]], *, drain_s: float
) -> None:
    """Cancel active client handlers and close the listener within `drain_s`, or exit."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + drain_s
    pending = list(clients)
    for task in pending:
        task.cancel()
    if pending:
        _, still_pending = await asyncio.wait(pending, timeout=drain_s)
        if still_pending:
            dump_and_exit(f"shutdown cleanup did not finish within {drain_s:g}s")
    try:
        async with asyncio.timeout(max(deadline - loop.time(), 0.0)):
            await server.wait_closed()
    except TimeoutError:
        dump_and_exit(f"shutdown cleanup did not finish within {drain_s:g}s")


# meiva:note
# One request line as the daemon reads it; see `WireRequest`.
_WIRE_REQUEST = TypeAdapter(WireRequest)


class ComputerMcpDaemon(session.LocalTargetMixin):
    """Unix-socket server for the computer-mcp line protocol."""

    def __init__(
        self,
        config: ComputerUseConfig,
        db: Database | None,
        sock: str,
        *,
        helper: DesktopHelper | None,
        clock: Clock,
        home: Path,
        local_machine: str | None = None,
        gateway_access: GatewayAccess | None = None,
        user_home: Path | None = None,
        remote_helper_factory: Callable[[RemoteHostConfig, int | None], DesktopHelper]
        | None = None,
        cluster_tool_caller: ClusterToolCaller | None = None,
        source_sha: str | None = None,
        audit_store: SqliteAuditStore | None = None,
        darwin_sqlite: bool = False,
    ) -> None:
        self._source_sha = source_sha
        self._db, self._helper, self._clock, self._home, self._sock = db, helper, clock, home, sock
        self._audit_store: SqliteAuditStore | None = (
            audit_store
            if audit_store is not None
            else (
                SqliteAuditStore(audit_db_path(home), darwin=darwin_sqlite) if db is None else None
            )
        )
        self._router: RemoteTransportRouter[DesktopHelper] = RemoteTransportRouter(
            db=db,
            clock=clock,
            home=home,
            local_machine=local_machine,
            gateway_access=gateway_access,
            user_home=user_home,
            lease_s=config.computer_use_lease_s,
            remote_helper_factory=remote_helper_factory,
            cluster_tool_caller=cluster_tool_caller,
        )
        self._targets = session.TargetSessionRegistry(config, timers=clock)
        # Phase 2 audit envelope: task_id -> computer_session_start/end.
        self._task_sessions = TaskSessionTracker(idle_s=config.computer_use_session_idle_s)
        # Active client handler tasks, so shutdown can close them instead of
        # hanging in server.wait_closed() behind a client that never disconnects.
        self._clients: set[asyncio.Task[None]] = set()

    def _state_for(self, target_uri: str) -> session.TargetSessionState:
        return self._targets.state_for(target_uri)

    def close(self) -> None:
        self._targets.cancel_all_reminders()
        self._router.close()
        if self._audit_store is not None:
            self._audit_store.close()

    async def run_reminder_loop(self, stop: asyncio.Event) -> None:
        await self._targets.run_reminder_loop(stop, db=self._db, now_fn=self._clock.now)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            with suppress(ConnectionResetError, BrokenPipeError):
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    try:
                        req = _WIRE_REQUEST.validate_json(line)
                    except ValueError as e:
                        resp: Response = {
                            "id": None,
                            "ok": False,
                            "error": f"JSON parse error: {e}",
                        }
                        writer.write((json.dumps(resp) + "\n").encode())
                        await writer.drain()
                        continue
                    resp = await self._dispatch(req)
                    writer.write((json.dumps(resp, ensure_ascii=False) + "\n").encode())
                    await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def _dispatch(self, req: WireRequest) -> Response:
        req_id = req.get("id")
        if not isinstance(req_id, int) or isinstance(req_id, bool):
            return {"id": None, "ok": False, "error": "request id must be an integer"}
        method = req.get("method")
        if method == "ping":
            return ping_response(req_id, source_sha=self._source_sha, home=str(self._home))
        if method == "status":
            return {
                "id": req_id,
                "ok": True,
                "result": {
                    "local_available": self._helper is not None,
                    "holder": self._targets.state_for("local").screen.holder,
                    "holders": self._targets.holders_snapshot(),
                },
            }
        if method == "list_tools":
            return {"id": req_id, "ok": True, "result": TOOLS}
        if method != "call_tool":
            return {"id": req_id, "ok": False, "error": f"unknown method {method!r}"}
        tool = req.get("tool") or ""
        raw_obj: object = req.get("args") or dict[str, object]()
        agent_id = req.get("agent_id")
        if not isinstance(tool, str) or not is_object_dict(raw_obj):
            return {
                "id": req_id,
                "ok": False,
                "error": "call_tool needs a 'tool' name and object 'args'",
            }
        if agent_id is not None and (not isinstance(agent_id, int) or isinstance(agent_id, bool)):
            return {"id": req_id, "ok": False, "error": "agent_id must be an integer"}
        return await self._call_tool(tool, raw_obj, agent_id, req_id)

    def _helper_for_target(self, target: ResolvedTarget, agent_id: int | None) -> DesktopHelper:
        if target.kind != "local":
            return self._router.ssh_helper_for(target.name, agent_id)
        if self._helper is None:
            raise PermissionsHelperError(NO_LOCAL_DESKTOP_ERR)
        return self._helper

    async def _call_tool(
        self, tool: str, args: dict[str, object], agent_id: int | None, req_id: int
    ) -> Response:
        raw_host = args.get("host")
        try:
            target = self._router.resolve(raw_host)
        except (TargetResolutionError, RemoteHostConfigError) as exc:
            return self._audit_reply(
                req_id,
                agent_id,
                tool,
                args,
                ("error", str(exc), None),
                target_host=str(raw_host or "local"),
            )
        tool_args = {k: v for k, v in args.items() if k != "host"}
        if target.kind == "meiva":
            return await self._call_cluster_tool(
                target.name, target.canonical_uri, tool, tool_args, agent_id, req_id
            )
        state = self._targets.state_for(target.canonical_uri)
        if tool == "acquire_control":
            return await self._acquire_control(agent_id, tool_args, req_id, target, state)
        if tool == "release_control":
            return await self._release_control(agent_id, tool_args, req_id, target, state)
        if target.kind == "local" and self._helper is None:
            return self._audit_reply(
                req_id,
                agent_id,
                tool,
                tool_args,
                ("error", NO_LOCAL_DESKTOP_ERR, None),
                target_host=target.canonical_uri,
            )
        newly_acquired, busy_err = await state.acquire_implicit(
            agent_id, priority_name=priority(tool_args), target_uri=target.canonical_uri
        )
        if busy_err is not None:
            return {"id": req_id, "ok": False, "error": busy_err}
        async with state.action_lock:
            return await self._execute_locked(
                target, state, tool, tool_args, agent_id, req_id, newly_acquired=newly_acquired
            )

    def _audit_reply(
        self,
        req_id: int,
        agent_id: int | None,
        tool: str,
        args: dict[str, object],
        verdict: tuple[str, str | None, dict[str, object] | None],
        *,
        target_host: str,
        helper: DesktopHelper | None = None,
        app_name: str | None = None,
        resp_error: str | None = None,
    ) -> Response:
        outcome, error, body = verdict
        session.emit_computer_action(
            self._db,
            agent_id,
            tool,
            args,
            outcome,
            error,
            result=body,
            helper=helper,
            app_name=app_name,
            target_host=target_host,
            audit_store=self._audit_store,
            now=self._clock.now(),
        )
        if body is None:
            return {"id": req_id, "ok": False, "error": resp_error or error or f"{tool} failed"}
        return {"id": req_id, "ok": True, "result": mcp_result(body)}

    async def _execute_locked(
        self,
        target: ResolvedTarget,
        state: session.TargetSessionState,
        tool: str,
        tool_args: dict[str, object],
        agent_id: int | None,
        req_id: int,
        *,
        newly_acquired: bool = False,
    ) -> Response:
        stamp, is_ssh = snapshot_stamp(self._clock.now()), target.kind == "ssh"
        run_sync = lambda: state.run_target_tool(  # noqa: E731
            lambda: self._helper_for_target(target, agent_id),
            tool,
            tool_args,
            agent_id,
            stamp=stamp,
            home=self._home,
            helper_errors=(PermissionsHelperError, TargetResolutionError, RemoteHostConfigError),
            capture_app=is_ssh,
        )
        result, error, aborted, app_name, helper = (
            await asyncio.to_thread(run_sync) if is_ssh else run_sync()
        )
        if aborted:
            state.cancel_reminder()
            _ = await state.screen.release(None)
            state.mouse_holder = None
        elif newly_acquired and agent_id is not None and (helper is None or (is_ssh and error)):
            state.cancel_reminder()
            _ = await state.screen.release(agent_id)
        elif agent_id is not None and helper is not None:
            now_dt = self._clock.now()
            session.note_task_session(
                self._task_sessions,
                self._db,
                agent_id,
                tool,
                tool_args,
                now_ts=now_dt.timestamp(),
                audit_store=self._audit_store,
                now=now_dt,
            )
        if error is None and result is not None:
            state.attach_in_band_lease_reminder(
                result, agent_id, target_uri=target.canonical_uri, now=self._clock.now()
            )
        return self._audit_reply(
            req_id,
            agent_id,
            tool,
            tool_args,
            ("error" if error is not None else "ok", error, result),
            target_host=target.canonical_uri,
            helper=None if is_ssh else helper,
            app_name=app_name,
        )

    async def _call_cluster_tool(
        self,
        machine: str,
        target_uri: str,
        tool: str,
        tool_args: dict[str, object],
        agent_id: int | None,
        req_id: int,
    ) -> Response:
        outcome, error, result = "ok", None, None
        try:
            result = await asyncio.to_thread(
                self._router.call_cluster_peer,
                machine,
                tool=tool,
                args=tool_args,
                agent_id=agent_id,
                stamp=snapshot_stamp(self._clock.now()),
            )
        except Exception as exc:
            outcome, error = "error", f"{type(exc).__name__}: {exc}"
        return self._audit_reply(
            req_id, agent_id, tool, tool_args, (outcome, error, result), target_host=target_uri
        )

    async def _acquire_control(
        self,
        agent_id: int | None,
        args: dict[str, object],
        req_id: int,
        target: ResolvedTarget,
        state: session.TargetSessionState,
    ) -> Response:
        def _remote_acq(ttl: int) -> dict[str, object]:
            return self._router.acquire_remote_ssh(target.name, agent_id, ttl_seconds=ttl)

        verdict = await session.acquire_target_control(
            state,
            agent_id=agent_id,
            args=args,
            target_kind=target.kind,
            target_uri=target.canonical_uri,
            local_available=self._helper is not None,
            acquire_remote=_remote_acq if target.kind == "ssh" else None,
            default_lease_s=self._targets.default_lease_s,
            now_fn=self._clock.now,
        )
        return self._audit_reply(
            req_id, agent_id, "acquire_control", args, verdict, target_host=target.canonical_uri
        )

    async def _release_control(
        self,
        agent_id: int | None,
        args: dict[str, object],
        req_id: int,
        target: ResolvedTarget,
        state: session.TargetSessionState,
    ) -> Response:
        def _remote_rel() -> tuple[bool, str | None]:
            return self._router.release_remote_ssh(target.name, force=bool(args.get("force")))

        helper = self._helper if target.kind == "local" else None
        outcome, error, body, resp_err = await session.release_target_control(
            state,
            agent_id=agent_id,
            args=args,
            target_kind=target.kind,
            target_uri=target.canonical_uri,
            helper=helper,
            release_remote=_remote_rel if target.kind == "ssh" else None,
        )
        return self._audit_reply(
            req_id,
            agent_id,
            "release_control",
            args,
            (outcome, error, body),
            target_host=target.canonical_uri,
            helper=helper,
            resp_error=resp_err,
        )


async def socket_in_use(path: Path) -> bool:
    """True when a live process is already listening on ``path``.

    A successful connect proves an occupant; ``FileNotFoundError`` /
    ``ConnectionRefusedError`` mean a stale socket (nobody listening) and are
    safe to unlink. Any other error is treated as occupied — fail closed
    rather than risk stealing a live instance's socket (same guard as
    browser-mcp; without it a second daemon spawned by a watchdog that
    misjudged the first dead steals the socket and orphans the live one).
    """
    try:
        reader, writer = await asyncio.open_unix_connection(path=path)
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    except OSError:
        return True
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()
    del reader  # nothing to close on a StreamReader; the writer close suffices
    return True


async def _serve_client(
    daemon: ComputerMcpDaemon, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Run one client connection (the tracked task's coroutine).

    A client's failure ends its connection, never the daemon the clients' group lives in.
    """
    try:
        await daemon.handle(reader, writer)
    except Exception:
        logger.exception("[computer-mcp] client handler failed")


def tracked_client(
    daemon: ComputerMcpDaemon,
    clients: asyncio.TaskGroup,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> asyncio.Task[None]:
    """Spawn the per-connection handler as a tracked task (cancellable at shutdown)."""
    task = clients.create_task(_serve_client(daemon, reader, writer))
    daemon._clients.add(task)
    task.add_done_callback(daemon._clients.discard)
    return task


async def run(
    sock: str,
    *,
    database: Callable[[], Database | None] | None = None,
    helper: DesktopHelper | None,
    clock: Clock,
    home: Path,
    local_machine: str | None = None,
    gateway_access: GatewayAccess | None = None,
    user_home: Path | None = None,
    source_sha: str | None = None,
    config: ComputerUseConfig | None = None,
    audit_store: SqliteAuditStore | None = None,
    darwin_sqlite: bool = False,
) -> None:
    resolved_config = computer_use_config() if config is None else config
    daemon = ComputerMcpDaemon(
        resolved_config,
        None if database is None else database(),
        sock,
        helper=helper,
        clock=clock,
        home=home,
        local_machine=local_machine,
        gateway_access=gateway_access,
        user_home=user_home,
        source_sha=source_sha,
        audit_store=audit_store,
        darwin_sqlite=darwin_sqlite,
    )
    path = Path(daemon._sock)
    ensure_mcp_socket_parent(path)
    if await socket_in_use(path):
        logger.error(
            "[computer-mcp] socket {} already served by a live daemon; refusing to start", path
        )
        raise SystemExit(1)
    with suppress(OSError):
        path.unlink()
    async with asyncio.TaskGroup() as clients:
        server = await asyncio.start_unix_server(
            lambda r, w: tracked_client(daemon, clients, r, w), path=str(path), limit=LINE_LIMIT
        )
        logger.info(f"[computer-mcp] listening on {path}")
        watchdog = guard_loop_liveness(
            asyncio.get_running_loop(), resolved_config.computer_use_loop_stall_s, timers=clock
        )
        stop = asyncio.Event()
        reminder_task = clients.create_task(daemon.run_reminder_loop(stop))
        for sig in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError):
                asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        try:
            await stop.wait()
        finally:
            stop.set()
            _ = reminder_task.cancel()
            watchdog.stop()
            server.close()
            try:
                await asyncio.wait_for(asyncio.to_thread(watchdog.join, 1.0), timeout=1.0)
            except TimeoutError:
                dump_and_exit("loop watchdog did not stop within 1.0s")
            if watchdog.is_alive():
                dump_and_exit("loop watchdog did not stop within 1.0s")
            await bounded_cleanup(
                server, daemon._clients, drain_s=resolved_config.computer_use_shutdown_drain_s
            )
            daemon.close()
            with suppress(OSError):
                path.unlink()
            logger.info("[computer-mcp] shutting down")


@dataclass(frozen=True)
class DaemonEntry:
    image: LoadedCommit
    machine: ConfiguredMachineIdentity
    gate: ProcessDbGate
    direct_url: ClusterDirectUrl


def prepare_entry(image: LoadedCommit, machine_config: ConfigBoot, *, home: Path) -> DaemonEntry:
    machine = ConfiguredMachineIdentity(machine_config)
    gate = ProcessDbGate(
        version=CodeVersion(image).get, process="computer-mcp", end_process=hard_exit
    )
    return DaemonEntry(
        image=image,
        machine=machine,
        gate=gate,
        direct_url=ClusterDirectUrl(machine.host, home=home),
    )


@dataclass(frozen=True)
class ComputerMcpArgs:
    home: Path | None = None
    socket: Path | None = None


def parse_args(argv: Sequence[str] | None = None) -> ComputerMcpArgs:
    parser = argparse.ArgumentParser(description="Shared computer-use MCP daemon")
    _ = parser.add_argument("--home", type=Path, default=None)
    _ = parser.add_argument("--socket", type=Path, default=None)
    ns = vars(parser.parse_args(argv))
    return ComputerMcpArgs(
        home=ns["home"] if isinstance(ns["home"], Path) else None,
        socket=ns["socket"] if isinstance(ns["socket"], Path) else None,
    )


def _boot_config(home: Path | None) -> tuple[ConfigBoot, Path, bool]:
    if home is not None:
        resolved = home.expanduser().resolve()
        env = {**os.environ, MEIVA_HOME_ENV: str(resolved), CONFIG_FETCH_ENV: "skip"}
        config = ConfigBoot(environment=env)
        config.boot()
        return config, resolved, True
    env = dict(os.environ)
    pg_free = not env.get("MEIVA_DB_URL")
    if pg_free and CONFIG_FETCH_ENV not in env:
        env[CONFIG_FETCH_ENV] = "skip"
        config = ConfigBoot(environment=env)
    else:
        config = ConfigBoot()
    config.boot()
    return config, meiva_home().resolve(), pg_free


def _safe_machine_name(machine: ConfiguredMachineIdentity) -> str:
    try:
        return machine.name()
    except MachineNameMissing:
        return socket.gethostname()


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    image = LoadedCommit.capture()
    machine_config, process_home, pg_free = _boot_config(args.home)
    machine = ConfiguredMachineIdentity(machine_config)
    database: Callable[[], Database | None] | None
    if pg_free:
        database = None
    else:
        entry = prepare_entry(image, machine_config, home=process_home)
        database = lambda: Database.from_settings(gate=entry.gate, direct_url=entry.direct_url)  # noqa: E731
    clock = Clock(clock_config_from_boot(machine_config), timers=SYSTEM_TIMERS)
    pipeline = build_pipeline(
        machine=machine,
        home=process_home,
        now=clock.now,
        otlp_enabled=lambda: machine_config.view.observability.telemetry_otlp_enabled,
        otlp_endpoint=lambda: machine_config.view.observability.telemetry_otlp_endpoint,
        rng=random.SystemRandom(),
    )
    init_gateway_process(
        name="computer-mcp",
        producer=lambda: pipeline,
        machine_reader=lambda: _safe_machine_name(machine),
        image=image,
        home=process_home,
    )
    host = Host.system(environ=machine_config.process_environment())
    local_helper: DesktopHelper | None = (
        helper_client(home=process_home)
        if machine_config.view.services.permissions_helper_enabled
        and permissions_helper_incapability(host=host) is None
        else None
    )
    sock = str(
        args.socket.expanduser().resolve() if args.socket else computer_mcp_socket(process_home)
    )
    asyncio.run(
        run(
            sock,
            database=database,
            helper=local_helper,
            clock=clock,
            home=process_home,
            local_machine=_safe_machine_name(machine),
            gateway_access=gateway_access_from_boot(machine_config),
            user_home=Path.home(),
            source_sha=image.sha,
            config=from_daemon_settings(machine_config.view.daemon),
            darwin_sqlite=host.platform.system == "darwin",
        )
    )


if __name__ == "__main__":
    from base.log import prepare_process_logging

    prepare_process_logging()
    main()
