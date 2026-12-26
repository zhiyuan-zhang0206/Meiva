"""Per-machine shared computer-use MCP service.

Serializes desktop actions through `PermissionsHelper.app` (`helper_client`) with
physical-pixel Retina scaling, Vision OCR (`find_text`, `click_text`, `snapshot`),
screen ownership leases (`session.py`) and structured action telemetry.

Run: `.venv/bin/python -m meiva_meta_harness.desktop.computer.mcp_daemon [--meiva-home <meiva-home>]`
"""

from __future__ import annotations

import argparse
import asyncio
import faulthandler
import json
import os
import socket
import sys
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.host.desktop_mcp import DesktopForwardRequest, validate_host_arg
from base.api_contracts.host.status import ComputerDaemonStatus
from base.api_contracts.identity import InvalidAgentIdentityError, parse_agent_uuid
from base.api_contracts.machine_identity import MachineFacts, MachineNameMissing
from base.clock import Clock, Timers
from base.clock.system_zone import system_clock
from base.daemon.shutdown import shutdown_event
from base.host.boundary.json_values import is_object_dict
from base.host.env.port_table import FIXED_PORTS
from base.host.env.process_lifecycle import ProcessKind, SidecarKind
from base.host.env.processes import ProcessHomes, process_environment
from base.host.system.hostport import Host
from base.host.system.probes import permissions_helper_incapability
from base.log import logger
from base.native_process.loaded_commit import LoadedCommit
from base.paths import computer_mcp_socket, desktop_peer_socket, ensure_mcp_socket_parent
from base.paths.home import user_home as resolve_user_home
from base.telemetry.process_logging import init_gateway_process
from meiva_meta_harness.desktop.peer_forward import (
    DesktopForwardError,
    DesktopPeerForwarder,
    UnixDesktopPeerForwarder,
    finish_computer_snapshot_result,
    require_no_nested_host,
    split_host_arg,
)
from meiva_meta_harness.desktop.sidecar_launch import add_launch_arguments, resolve_launch
from meiva_meta_harness.host.permissions_helper.client import helper_client

from . import session
from .action_telemetry import emit_computer_action
from .config import (
    COMPUTER_USE_CONFIG,
    NO_LOCAL_DESKTOP_ERR,
    ComputerUseConfig,
    beat_interval_s,
    effective_stall_s,
    loop_is_silent,
)
from .execute import TOOLS, DesktopHelper, mcp_result, priority
from .protocol import Response, WireRequest, ping_response
from .screen import snapshot_path, snapshot_stamp

# A snapshot PNG can be multi-MB on one line; lift the stream buffer cap well
# above StreamReader's 64KiB default (same limit as the browser daemon).
LINE_LIMIT = 64 * 1024 * 1024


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
    stack, then exit for a launchd restart.

    Anything that reaches here passed its configured bound while the unit was
    still not serving; the only exit left that the supervisor can act on is a
    dead process. Raw stderr writes, not logging: the log path may be what is
    blocked. The launchd job captures stderr into its stderr log, so
    the dump — the forensics the wedge lacked — survives the exit.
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
# so a user tuning the window down cannot trip a healthy loop; a tiny window is floored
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


class ComputerMcpDaemon:
    """Unix-socket server for the computer-mcp line protocol."""

    def __init__(
        self,
        config: ComputerUseConfig,
        sock: str,
        *,
        helper: DesktopHelper | None,
        clock: Clock,
        home: Path,
        swiftc: str | None,
        source_sha: str | None = None,
        local_host: str | None = None,
        forwarder: DesktopPeerForwarder | None = None,
    ) -> None:
        self._source_sha = source_sha
        self._helper, self._clock, self._home, self._sock = helper, clock, home, sock
        self._swiftc = swiftc
        self._local_host = local_host
        self._forwarder = forwarder
        self._default_lease_s = config.computer_use_lease_s
        self._state = session.DesktopState.create(config, timers=clock)
        # Active client handler tasks, so shutdown can close them instead of
        # hanging in server.wait_closed() behind a client that never disconnects.
        self._clients: set[asyncio.Task[None]] = set()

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

    def _parse_call_tool(
        self, req: WireRequest, req_id: int
    ) -> tuple[str, dict[str, object], UUID | None, str | None] | Response:
        tool = req.get("tool") or ""
        raw_obj: object = req.get("args") or dict[str, object]()
        raw_agent = req.get("agent_id")
        if not isinstance(tool, str) or not is_object_dict(raw_obj):
            return {
                "id": req_id,
                "ok": False,
                "error": "call_tool needs a 'tool' name and object 'args'",
            }
        try:
            agent_id = None if raw_agent is None else parse_agent_uuid(str(raw_agent))
        except InvalidAgentIdentityError:
            return {"id": req_id, "ok": False, "error": "agent_id must be an Agent UUID"}
        raw_source = req.get("source_host")
        try:
            source_host = None if raw_source is None else validate_host_arg(raw_source)
        except (TypeError, ValueError) as exc:
            return {"id": req_id, "ok": False, "error": str(exc)}
        return tool, raw_obj, agent_id, source_host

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
                "result": ComputerDaemonStatus(
                    local_available=self._helper is not None,
                    holder=self._state.screen.holder,
                ).model_dump(mode="json"),
            }
        if method == "list_tools":
            return {"id": req_id, "ok": True, "result": TOOLS}
        if method != "call_tool":
            return {"id": req_id, "ok": False, "error": f"unknown method {method!r}"}
        parsed = self._parse_call_tool(req, req_id)
        if isinstance(parsed, dict):
            return parsed
        tool, raw_obj, agent_id, source_host = parsed
        return await self._call_tool(tool, raw_obj, agent_id, req_id, source_host=source_host)

    async def _forward_remote(
        self,
        req_id: int,
        target_host: str,
        tool: str,
        args: dict[str, object],
        agent_id: UUID | None,
    ) -> Response:
        if self._forwarder is None:
            return {
                "id": req_id,
                "ok": False,
                "error": "fleet peer forwarding is unavailable on this host",
            }
        try:
            reply = await self._forwarder.forward(
                DesktopForwardRequest(
                    target_host=target_host,
                    service="computer",
                    tool=tool,
                    args=args,
                    agent_id=agent_id,
                )
            )
            result = dict(reply.result or {})
            if tool == "snapshot" and reply.artifact_file is not None:
                stamp = reply.artifact_stamp or snapshot_stamp(self._clock.now())
                local_path = snapshot_path(agent_id, stamp=stamp, home=self._home)
                result = await asyncio.to_thread(
                    finish_computer_snapshot_result,
                    result,
                    reply.artifact_file,
                    local_path=local_path,
                    remote_path=reply.artifact_remote_path,
                )
        except (DesktopForwardError, ValueError, OSError) as exc:
            return {"id": req_id, "ok": False, "error": str(exc)}
        return {"id": req_id, "ok": True, "result": result}

    async def _call_tool(
        self,
        tool: str,
        args: dict[str, object],
        agent_id: UUID | None,
        req_id: int,
        *,
        source_host: str | None = None,
    ) -> Response:
        try:
            require_no_nested_host(args, source_host=source_host)
            target_host, clean_args = split_host_arg(args, local_host=self._local_host)
        except (TypeError, ValueError) as exc:
            return self._audit_reply(
                req_id,
                agent_id,
                tool,
                args,
                ("error", str(exc), None),
                source_host=source_host,
            )
        if target_host is not None:
            return await self._forward_remote(req_id, target_host, tool, clean_args, agent_id)
        if unknown := _unknown_arguments(tool, clean_args):
            error = f"computer tool {tool!r} got unknown argument(s): {', '.join(unknown)}"
            return self._audit_reply(
                req_id,
                agent_id,
                tool,
                clean_args,
                ("error", error, None),
                source_host=source_host,
            )
        state = self._state
        if tool == "acquire_control":
            verdict = await state.acquire_control(
                agent_id,
                clean_args,
                local_available=self._helper is not None,
                default_lease_s=self._default_lease_s,
                now_fn=self._clock.now,
            )
            return self._audit_reply(
                req_id, agent_id, tool, clean_args, verdict, source_host=source_host
            )
        if tool == "release_control":
            outcome, error, body, resp_err = await state.release_control(
                agent_id, clean_args, helper=self._helper
            )
            return self._audit_reply(
                req_id,
                agent_id,
                tool,
                clean_args,
                (outcome, error, body),
                helper=self._helper,
                resp_error=resp_err,
                source_host=source_host,
            )
        if self._helper is None:
            return self._audit_reply(
                req_id,
                agent_id,
                tool,
                clean_args,
                ("error", NO_LOCAL_DESKTOP_ERR, None),
                source_host=source_host,
            )
        busy_err = await state.acquire_implicit(agent_id, priority_name=priority(clean_args))
        if busy_err is not None:
            return {"id": req_id, "ok": False, "error": busy_err}
        async with state.action_lock:
            return await self._execute_locked(
                self._helper, tool, clean_args, agent_id, req_id, source_host=source_host
            )

    def _audit_reply(
        self,
        req_id: int,
        agent_id: UUID | None,
        tool: str,
        args: dict[str, object],
        verdict: tuple[str, str | None, dict[str, object] | None],
        *,
        helper: DesktopHelper | None = None,
        resp_error: str | None = None,
        source_host: str | None = None,
    ) -> Response:
        outcome, error, body = verdict
        emit_computer_action(
            agent_id,
            tool,
            args,
            outcome,
            error,
            result=body,
            helper=helper,
            source_host=source_host,
        )
        if body is None:
            return {"id": req_id, "ok": False, "error": resp_error or error or f"{tool} failed"}
        return {"id": req_id, "ok": True, "result": mcp_result(body)}

    async def _execute_locked(
        self,
        helper: DesktopHelper,
        tool: str,
        args: dict[str, object],
        agent_id: UUID | None,
        req_id: int,
        *,
        source_host: str | None = None,
    ) -> Response:
        state = self._state
        result, error, aborted = state.run_tool(
            helper,
            tool,
            args,
            agent_id,
            stamp=snapshot_stamp(self._clock.now()),
            home=self._home,
            swiftc=self._swiftc,
        )
        if aborted:
            session.hide_badge(helper)
            _ = await state.screen.release(None)
            state.mouse_holder = None
        if error is None and result is not None:
            state.attach_in_band_lease_reminder(result, agent_id, now=self._clock.now())
        return self._audit_reply(
            req_id,
            agent_id,
            tool,
            args,
            ("error" if error is not None else "ok", error, result),
            helper=helper,
            source_host=source_host,
        )


# meiva:note
# Argument names the tool does not declare. Ignoring one would act on this desktop for a caller
# that asked for something else. An unknown tool name is left to the dispatch to report.
def _unknown_arguments(tool: str, args: dict[str, object]) -> list[str]:
    schema = next(
        (declared["input_schema"] for declared in TOOLS if declared["name"] == tool), None
    )
    if not is_object_dict(schema):
        return []
    properties = schema.get("properties")
    if not is_object_dict(properties):
        raise TypeError(f"computer tool {tool!r} declares no properties")
    return sorted(args.keys() - properties.keys())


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
    helper: DesktopHelper | None,
    clock: Clock,
    home: Path,
    swiftc: str | None,
    source_sha: str | None = None,
    config: ComputerUseConfig,
    local_host: str | None = None,
    forwarder: DesktopPeerForwarder | None = None,
) -> None:
    daemon = ComputerMcpDaemon(
        config,
        sock,
        helper=helper,
        clock=clock,
        home=home,
        swiftc=swiftc,
        source_sha=source_sha,
        local_host=local_host,
        forwarder=forwarder,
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
    async with shutdown_event() as stop, asyncio.TaskGroup() as clients:
        server = await asyncio.start_unix_server(
            lambda r, w: tracked_client(daemon, clients, r, w), path=str(path), limit=LINE_LIMIT
        )
        logger.info(f"[computer-mcp] listening on {path}")
        watchdog = guard_loop_liveness(
            asyncio.get_running_loop(), config.computer_use_loop_stall_s, timers=clock
        )
        try:
            await stop.wait()
        finally:
            stop.set()
            watchdog.stop()
            server.close()
            try:
                await asyncio.wait_for(asyncio.to_thread(watchdog.join, 1.0), timeout=1.0)
            except TimeoutError:
                dump_and_exit("loop watchdog did not stop within 1.0s")
            if watchdog.is_alive():
                dump_and_exit("loop watchdog did not stop within 1.0s")
            await bounded_cleanup(
                server, daemon._clients, drain_s=config.computer_use_shutdown_drain_s
            )
            with suppress(OSError):
                path.unlink()
            logger.info("[computer-mcp] shutting down")


@dataclass(frozen=True)
class ComputerMcpArgs:
    home: Path | None = None
    socket: Path | None = None
    machine_name: str = ""


def parse_args(argv: Sequence[str] | None = None) -> ComputerMcpArgs:
    parser = argparse.ArgumentParser(description="Shared computer-use MCP daemon")
    _ = parser.add_argument("--meiva-home", dest="home", type=Path, default=None)
    _ = parser.add_argument("--socket", type=Path, default=None)
    add_launch_arguments(parser)
    ns = vars(parser.parse_args(argv))
    return ComputerMcpArgs(
        home=ns["home"] if isinstance(ns["home"], Path) else None,
        socket=ns["socket"] if isinstance(ns["socket"], Path) else None,
        machine_name=ns["machine_name"] if isinstance(ns["machine_name"], str) else "",
    )


def _safe_machine_name(host_identity: MachineFacts) -> str:
    try:
        return host_identity.name()
    except MachineNameMissing:
        return socket.gethostname()


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    image = LoadedCommit.capture()
    homes = ProcessHomes.from_environment(os.environ, user_home=resolve_user_home())
    process_home = (homes.meiva_home if args.home is None else args.home.expanduser()).resolve()
    homes = replace(homes, meiva_home=process_home)
    env = process_environment(
        ProcessKind.SIDECAR, environ=os.environ, homes=homes, sidecar=SidecarKind.COMPUTER_MCP
    )
    launch = resolve_launch(name=args.machine_name)
    host_identity = MachineFacts.of(name=launch.name)
    clock = system_clock(env)
    init_gateway_process(
        name="computer-mcp",
        machine_reader=lambda: _safe_machine_name(host_identity),
        image=image,
        home=process_home,
    )
    host = Host.system(environ=env)
    local_helper: DesktopHelper | None = (
        helper_client(home=process_home, port=FIXED_PORTS["permissions_helper"])
        if permissions_helper_incapability(host=host) is None
        else None
    )
    sock = str(
        args.socket.expanduser().resolve() if args.socket else computer_mcp_socket(process_home)
    )
    asyncio.run(
        run(
            sock,
            helper=local_helper,
            clock=clock,
            home=process_home,
            swiftc=host.which("swiftc"),
            source_sha=image.sha,
            config=COMPUTER_USE_CONFIG,
            local_host=launch.name,
            forwarder=UnixDesktopPeerForwarder(desktop_peer_socket(process_home)),
        )
    )


if __name__ == "__main__":
    from base.log import prepare_process_logging

    prepare_process_logging()
    main()
