# meiva:note
# The host's side of the Execution Host: it spawns `python -I -B -X utf8 -m meiva_exec` as its
# own direct child over an inherited E7 socketpair, gives each agent an E8 connection, registers
# every spawned unit before releasing it, and respawns the Execution Host when it dies.
#
# - Registration. `spawned{agent, unit_id, pid}` enters the agent's registrar (the host SDK's
#   registration of that pid, a context manager); success answers `release`, failure `refuse`.
#   The unit's `exited` on E7, or the loss of the Execution Host, leaves it.
# - Loss. When E7 ends while the host is not stopping, every unit in flight is lost: its
#   registration is left, its submitter's E8 ends (`killed_by = exec_lost`), and the process group
#   of every leader it reported is killed in case a unit's own death watch could not run (a C
#   extension holding the GIL). The Execution Host is respawned at once and every agent gets a
#   new E8 connection. `CRASH_LIMIT` deaths within `CRASH_WINDOW_S` stop the respawns and turn the
#   host's health component down. There is no other way to run a unit.
# - Stop. `aclose` closes E7; the Execution Host stops every unit (SIGTERM, `SHUTDOWN_GRACE_S`,
#   SIGKILL) and exits.
# meiva:link meiva_exec/README.md

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import socket
import subprocess
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from base.daemon.health_schema import DOWN, OK, component
from base.native_process.exec_domain import KILL_GRACE_S
from base.native_process.process_control import ProcessControl

from .client import HarnessLink, lost
from .decisions import CRASH_WINDOW_S, SHUTDOWN_GRACE_S, CrashWindow
from .protocol import Exited, FrameError, Harness, Refuse, Release, Run, Spawned
from .wire import FramedSocket

_log = logging.getLogger(__name__)

# meiva:note
# How long a stopping host waits for the Execution Host to stop its units and exit before it
# kills it; the units' own death watch then ends their groups.
_STOP_TIMEOUT_S = SHUTDOWN_GRACE_S + KILL_GRACE_S + 3.0

type Registrar = Callable[[int], AbstractContextManager[None]]


# meiva:note
# What the host hands its Execution Host: the interpreter (the host's own, so a unit keeps the
# host's TCC identity), the environment and the working directory.
@dataclass(frozen=True)
class ExecHostLaunch:
    executable: str
    environ: Mapping[str, str] = field(repr=False)
    cwd: Path


@dataclass(frozen=True)
class SupervisorPorts:
    process_control: ProcessControl
    monotonic: Callable[[], float]


# meiva:note
# One agent's way to run units, across the Execution Host's lives: each run goes over the E8
# connection of the life it starts in. `registrar` is None when the agent has no host SDK, and its
# units are released without a registration.
class AgentExecLink:
    def __init__(self, supervisor: ExecHostSupervisor, agent: str) -> None:
        self.supervisor = supervisor
        self.agent = agent
        self.registrar: Registrar | None = None
        self.link: HarnessLink | None = None
        # meiva:note
        # The Execution Host's end of this agent's E8 pair, kept open here for the life of the
        # link. XNU can shut down a unix socket that is closed while it is in flight in an
        # SCM_RIGHTS message (the receiver reads end-of-file at once), so the sender keeps its
        # descriptor until the link ends. The Execution Host's death is therefore not an
        # end-of-file on E8; the loss of E7 closes the link.
        self.peer: socket.socket | None = None
        self.connecting = asyncio.Lock()

    # meiva:note
    # The Execution Host is gone (reaped): closing the kept end lets the link read what the
    # Execution Host wrote before it died, then end-of-file, which ends its runs as `exec_lost`.
    def disconnect(self) -> None:
        self.link = None
        if self.peer is not None:
            self.peer.close()
            self.peer = None

    async def run(
        self, spec: Run, *, on_output: Callable[[str], object], cancel: asyncio.Event
    ) -> Exited:
        link = await self.supervisor.current_link(self)
        if link is None:
            return lost(spec.unit_id)
        return await link.run(spec, on_output=on_output, cancel=cancel)


# meiva:note
# The host health component for the Execution Host: down once the crash loop stopped respawning
# it, which turns the host's `/healthz` into 503.
def health_component(*, failed: bool, deaths: Sequence[float]) -> dict[str, object]:
    detail = f"{len(deaths)} deaths within {CRASH_WINDOW_S:.0f}s"
    if failed:
        return component("exec_host", DOWN, detail=f"crash loop ({detail}); not respawned")
    return component("exec_host", OK, detail=detail if deaths else None)


class ExecHostSupervisor:
    def __init__(self, launch: ExecHostLaunch, ports: SupervisorPorts) -> None:
        self.launch = launch
        self.ports = ports
        self.agents: dict[str, AgentExecLink] = {}
        self.registrations: dict[str, AbstractContextManager[None]] = {}
        self.leaders: dict[str, int] = {}
        self.process: asyncio.subprocess.Process | None = None
        self.control: FramedSocket | None = None
        self.window = CrashWindow()
        self.failed = False
        self.stopping = False
        self.ready = asyncio.Event()
        self.watch: asyncio.Task[None] | None = None

    @property
    def pid(self) -> int | None:
        return None if self.process is None else self.process.pid

    def health(self) -> dict[str, object]:
        return health_component(failed=self.failed, deaths=self.window.deaths)

    async def start(self) -> None:
        await self._spawn()
        self.watch = asyncio.create_task(self._watch())

    # meiva:note
    # The agent's link, attached to the running Execution Host now if it was not yet.
    async def attach(self, agent: str, registrar: Registrar | None) -> AgentExecLink:
        attached = self.agents.get(agent)
        if attached is None:
            attached = AgentExecLink(self, agent)
            self.agents[agent] = attached
        attached.registrar = registrar
        return attached

    async def current_link(self, attached: AgentExecLink) -> HarnessLink | None:
        _ = await self.ready.wait()
        async with attached.connecting:
            if self.failed or self.stopping:
                return None
            if attached.link is None:
                try:
                    await self._connect(attached)
                except OSError:
                    return None
            return attached.link

    async def _spawn(self) -> None:
        mine, theirs = socket.socketpair()
        try:
            self.process = await asyncio.create_subprocess_exec(
                self.launch.executable,
                "-I",
                "-B",
                "-X",
                "utf8",
                "-m",
                "meiva_exec",
                "--control-fd",
                str(theirs.fileno()),
                pass_fds=(theirs.fileno(),),
                stdin=subprocess.DEVNULL,
                env=dict(self.launch.environ),
                cwd=self.launch.cwd,
            )
        except BaseException:
            mine.close()
            raise
        finally:
            theirs.close()
        self.control = FramedSocket(mine)
        for attached in self.agents.values():
            attached.disconnect()
        self.ready.set()
        _log.info("Execution Host started (pid %s)", self.process.pid)

    async def _connect(self, attached: AgentExecLink) -> None:
        control = self.control
        if control is None:
            raise RuntimeError("the Execution Host is not running")
        mine, theirs = socket.socketpair()
        try:
            await control.send(Harness(attached.agent), fd=theirs.fileno())
        except BaseException:
            mine.close()
            theirs.close()
            raise
        attached.link = HarnessLink(mine)
        attached.peer = theirs

    async def _serve_control(self, control: FramedSocket) -> None:
        while True:
            try:
                received = await control.receive()
            except (FrameError, OSError) as error:
                _log.error("the Execution Host's control connection failed: %s", error)
                return
            if received is None:
                return
            frame = received.frame
            if isinstance(frame, Spawned):
                await self._register(control, frame)
            elif isinstance(frame, Exited):
                self._unregister(frame.unit_id)
            else:
                _log.error("the Execution Host sent %s on its control connection", frame)
                return

    async def _register(self, control: FramedSocket, frame: Spawned) -> None:
        attached = self.agents.get(frame.agent)
        self.leaders[frame.unit_id] = frame.pid
        registrar = None if attached is None else attached.registrar
        if registrar is not None:
            try:
                registration = registrar(frame.pid)
                _ = registration.__enter__()
            except Exception:
                _log.exception("could not register unit %s (pid %s)", frame.unit_id, frame.pid)
                with contextlib.suppress(OSError):
                    await control.send(Refuse(frame.unit_id))
                return
            self.registrations[frame.unit_id] = registration
        with contextlib.suppress(OSError):
            await control.send(Release(frame.unit_id))

    def _unregister(self, unit_id: str) -> None:
        _ = self.leaders.pop(unit_id, None)
        registration = self.registrations.pop(unit_id, None)
        if registration is not None:
            with contextlib.suppress(Exception):
                _ = registration.__exit__(None, None, None)

    def _settle_lost_units(self) -> None:
        for unit_id in list(self.registrations):
            self._unregister(unit_id)
        for leader in self.leaders.values():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                self.ports.process_control.killpg(leader, signal.SIGKILL)
        self.leaders.clear()

    async def _reap(self, timeout: float) -> int | None:
        process = self.process
        if process is None:
            return None
        try:
            return await asyncio.wait_for(process.wait(), timeout)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            return await process.wait()

    async def _watch(self) -> None:
        while True:
            control = self.control
            if control is None:
                return
            await self._serve_control(control)
            self.ready.clear()
            control.close()
            returncode = await self._reap(_STOP_TIMEOUT_S if self.stopping else 0.5)
            self._settle_lost_units()
            for attached in self.agents.values():
                attached.disconnect()
            if self.stopping:
                return
            _log.warning("Execution Host exited (%s); respawning it", returncode)
            if not await self._respawn():
                return

    # meiva:note
    # Respawn at once; a failed spawn counts as one more death. False once the crash window is
    # exhausted: the supervisor is then failed for the rest of the host's life.
    async def _respawn(self) -> bool:
        while True:
            self.window = self.window.record(self.ports.monotonic())
            if self.window.exhausted:
                self.failed = True
                self.ready.set()
                _log.error(
                    "Execution Host died %s times within %ss; not respawning it, "
                    "execute_code is unavailable until the host restarts",
                    len(self.window.deaths),
                    CRASH_WINDOW_S,
                )
                return False
            try:
                await self._spawn()
            except OSError:
                _log.exception("Execution Host could not be respawned")
                continue
            return True

    async def aclose(self) -> None:
        self.stopping = True
        if self.control is not None:
            self.control.close()
        if self.watch is not None:
            await self.watch
        self.ready.set()


@asynccontextmanager
async def running_exec_host(
    launch: ExecHostLaunch, ports: SupervisorPorts
) -> AsyncGenerator[ExecHostSupervisor]:
    supervisor = ExecHostSupervisor(launch, ports)
    await supervisor.start()
    try:
        yield supervisor
    finally:
        await supervisor.aclose()
