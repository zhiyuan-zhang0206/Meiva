# meiva:note
# The Execution Host's loop: the E7 control connection to the host, one E8 connection per
# harness, and the units running on them.
#
# - `harness{agent}` brings an E8 end (SCM_RIGHTS). Every unit that connection submits belongs to
#   that agent: the identity is the connection the host created, never a field a harness sends.
# - A unit reports `spawned` on E7 and waits for `release` (or `refuse`) before its code runs.
#   Its `exited` goes to its submitter on E8 and, once `spawned` was reported, to the host on E7.
# - A closed E8 cancels that harness's units. A closed E7 means the host is gone or stopping:
#   every unit is stopped (SIGTERM, `SHUTDOWN_GRACE_S`, then SIGKILL) and the loop returns, so the
#   process exits. Nothing here is durable, and nothing outlives the host.
# meiva:link meiva_exec/README.md

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from dataclasses import dataclass, field

from .protocol import (
    Cancel,
    Exited,
    FrameError,
    Harness,
    HarnessGone,
    KilledBy,
    Output,
    Refuse,
    Release,
    Run,
    RunReply,
    Spawned,
    StartError,
    StartErrorKind,
    UnitKind,
)
from .unit import ExecHostConfig, UnitPorts, UnitSignals, run_unit
from .wire import FramedSocket

_log = logging.getLogger(__name__)


@dataclass
class _Connection:
    agent: str
    link: FramedSocket
    units: set[str] = field(default_factory=set)
    reader: asyncio.Task[None] | None = None


@dataclass
class _Unit:
    connection: _Connection
    signals: UnitSignals
    task: asyncio.Task[None] | None = None


class ExecHostService:
    def __init__(self, control: FramedSocket, config: ExecHostConfig, ports: UnitPorts) -> None:
        self.control = control
        self.config = config
        self.ports = ports
        self.connections: dict[str, _Connection] = {}
        self.units: dict[str, _Unit] = {}

    async def serve(self) -> None:
        try:
            while True:
                try:
                    received = await self.control.receive()
                except FrameError as error:
                    _log.error("the host sent an invalid control frame: %s", error)
                    return
                if received is None:
                    return
                frame = received.frame
                match frame:
                    case Harness():
                        if received.fd is None:
                            raise FrameError("harness frame without its descriptor")
                        self._attach(frame.agent, socket.socket(fileno=received.fd))
                    case HarnessGone():
                        self._detach(frame.agent)
                    case Release():
                        self._signal(frame.unit_id, release=True)
                    case Refuse():
                        self._signal(frame.unit_id, release=False)
                    case _:
                        _log.error(
                            "the host sent %s on the control connection", type(frame).__name__
                        )
                        return
        finally:
            await self._shutdown()

    def _signal(self, unit_id: str, *, release: bool) -> None:
        unit = self.units.get(unit_id)
        if unit is None:
            return
        if release:
            unit.signals.release()
        else:
            unit.signals.refuse()

    def _attach(self, agent: str, sock: socket.socket) -> None:
        self._detach(agent)
        connection = _Connection(agent, FramedSocket(sock))
        connection.reader = asyncio.create_task(self._read_runs(connection))
        self.connections[agent] = connection

    def _detach(self, agent: str) -> None:
        connection = self.connections.pop(agent, None)
        if connection is None:
            return
        _cancel_units(self.units, connection)
        if connection.reader is not None:
            _ = connection.reader.cancel()
        connection.link.close()

    async def _read_runs(self, connection: _Connection) -> None:
        try:
            while True:
                received = await connection.link.receive()
                if received is None:
                    break
                frame = received.frame
                match frame:
                    case Run():
                        await self._start(connection, frame)
                    case Cancel():
                        if frame.unit_id in connection.units:
                            self.units[frame.unit_id].signals.cancel()
                    case _:
                        _log.error("agent %s sent %s on its run link", connection.agent, frame)
                        break
        except (FrameError, OSError) as error:
            _log.error("harness connection of agent %s failed: %s", connection.agent, error)
        finally:
            _cancel_units(self.units, connection)

    async def _start(self, connection: _Connection, spec: Run) -> None:
        if spec.unit_id in self.units:
            duplicate = StartError(StartErrorKind.DUPLICATE_UNIT, f"unit {spec.unit_id} is running")
            await _reply(
                connection, Exited(spec.unit_id, None, KilledBy.NONE, start_error=duplicate)
            )
            return
        unit = _Unit(connection, UnitSignals())
        self.units[spec.unit_id] = unit
        connection.units.add(spec.unit_id)
        unit.task = asyncio.create_task(self._run(unit, spec))

    async def _run(self, unit: _Unit, spec: Run) -> None:
        agent = unit.connection.agent
        spawned = False

        async def report_spawned(pid: int) -> None:
            nonlocal spawned
            await self.control.send(Spawned(agent, spec.unit_id, pid))
            spawned = True

        async def send_output(text: str) -> None:
            await _reply(unit.connection, Output(spec.unit_id, text))

        try:
            exited = await run_unit(
                spec,
                agent=agent,
                kind=UnitKind.EXEC_RUN,
                config=self.config,
                signals=unit.signals,
                ports=self.ports,
                report_spawned=report_spawned,
                send_output=send_output,
            )
        except Exception:
            _log.exception("unit %s of agent %s failed in the Execution Host", spec.unit_id, agent)
            exited = Exited(spec.unit_id, None, KilledBy.EXEC_LOST)
        finally:
            _ = self.units.pop(spec.unit_id, None)
            unit.connection.units.discard(spec.unit_id)
        await _reply(unit.connection, exited)
        if spawned:
            with contextlib.suppress(OSError):
                await self.control.send(exited)

    async def _shutdown(self) -> None:
        tasks = [unit.task for unit in self.units.values() if unit.task is not None]
        for unit in self.units.values():
            unit.signals.shutdown()
        if tasks:
            _ = await asyncio.gather(*tasks, return_exceptions=True)
        readers = [c.reader for c in self.connections.values() if c.reader is not None]
        for agent in list(self.connections):
            self._detach(agent)
        if readers:
            _ = await asyncio.gather(*readers, return_exceptions=True)
        self.control.close()


def _cancel_units(units: dict[str, _Unit], connection: _Connection) -> None:
    for unit_id in connection.units:
        unit = units.get(unit_id)
        if unit is not None:
            unit.signals.cancel()


async def _reply(connection: _Connection, frame: RunReply) -> None:
    with contextlib.suppress(OSError):
        await connection.link.send(frame)
