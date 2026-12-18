# meiva:note
# One unit's whole lifetime inside the Execution Host: the editable-install guard, the spawn into
# its own session and process group, the registration gate, the 50 ms poll (cancel > deadline >
# natural exit), the SIGINT / SIGTERM -> grace -> SIGKILL escalation, the group kill while the
# leader is unreaped, the reap and the bounded output drain.
#
# The gate: the unit blocks on its stdin pipe before any user code (`agent.execution.child`'s
# `die_with_host`). This process reports `spawned` to the host, and only when the host answers
# `release` (it registered the pid for the host SDK) does it write the one release byte. The write
# end then stays open until the leader is reaped, so end-of-file still means "parent gone" and the
# unit kills its own group.
#
# The memory sampler and its budget and pressure kills (E2) belong in the poll beat, beside
# `poll_stop`; they report through the same `killed_by`.
# meiva:link meiva_exec/README.md

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
import os
import signal
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

import psutil

from base.native_process.exec_domain import KILL_GRACE_S, ExecProcessDomain
from base.native_process.process_control import ProcessControl
from base.toolchain import editable_install

from .decisions import (
    OUTPUT_DRAIN_TIMEOUT_S,
    POLL_INTERVAL_S,
    SHUTDOWN_GRACE_S,
    Stop,
    killed_by,
    poll_stop,
    unit_argv,
    unit_environment,
)
from .protocol import Exited, KilledBy, Run, StartError, StartErrorKind, UnitKind

_log = logging.getLogger(__name__)

_RELEASE_BYTE = b"\x01"
_READ_BYTES = 1 << 16
_READS_PER_BEAT = 4


# meiva:note
# What the Execution Host knows about itself, read once by its entry: the interpreter every unit
# runs, the checkout that interpreter is installed from (None for a system interpreter, which has
# no checkout to guard) and the extra checkouts its editable install may name.
@dataclass(frozen=True)
class ExecHostConfig:
    executable: str
    source_root: Path | None
    editable_roots: tuple[Path, ...] = ()


# meiva:note
# What the service tells a running unit: the host's answer to `spawned`, a cancel from the
# submitter, the host's shutdown. Every change sets `changed`, which the gate waits on.
@dataclass
class UnitSignals:
    released: bool = False
    refused: bool = False
    cancel_requested: bool = False
    shutdown_requested: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def release(self) -> None:
        self.released = True
        self.changed.set()

    def refuse(self) -> None:
        self.refused = True
        self.changed.set()

    def cancel(self) -> None:
        self.cancel_requested = True
        self.changed.set()

    def shutdown(self) -> None:
        self.shutdown_requested = True
        self.changed.set()


@dataclass(frozen=True)
class UnitPorts:
    process_control: ProcessControl
    monotonic: Callable[[], float]
    asleep: Callable[[float], Awaitable[None]]


# meiva:note
# Inspect the interpreter's install before any unit starts; never repair it here.
def editable_guard(config: ExecHostConfig) -> StartError | None:
    if config.source_root is None:
        return None
    try:
        violations = editable_install.editable_install_violations(
            config.source_root, allowed_roots=config.editable_roots
        )
    except Exception as error:
        return StartError(StartErrorKind.EDITABLE_INSTALL_UNINSPECTABLE, str(error))
    if not violations:
        return None
    return StartError(
        StartErrorKind.EDITABLE_INSTALL_POISONED, "editable install is invalid", tuple(violations)
    )


class _OutputPipe:
    """The merged stdout/stderr pipe of one unit, read without blocking and decoded as UTF-8."""

    def __init__(self, stream: IO[bytes]) -> None:
        self.stream = stream
        self.fd = stream.fileno()
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.closed = False
        os.set_blocking(self.fd, False)

    # meiva:note
    # At most 256 KiB per beat, so output cannot starve the stop checks. `full` says the budget
    # was used up and more is probably waiting.
    def pump(self) -> tuple[str, bool]:
        if self.closed:
            return "", False
        parts: list[str] = []
        for _ in range(_READS_PER_BEAT):
            try:
                chunk = os.read(self.fd, _READ_BYTES)
            except BlockingIOError:
                return "".join(parts), False
            except OSError:
                chunk = b""
            if not chunk:
                parts.append(self.decoder.decode(b"", final=True))
                self.close()
                return "".join(parts), False
            parts.append(self.decoder.decode(chunk))
        return "".join(parts), True

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.stream.close()


def _leader_exited(leader: psutil.Process) -> bool:
    try:
        return leader.status() in {psutil.STATUS_DEAD, psutil.STATUS_ZOMBIE}
    except psutil.NoSuchProcess:
        return True


def _close_domain(domain: ExecProcessDomain) -> None:
    try:
        _ = domain.kill_and_reap()
    finally:
        if domain.proc.stdin is not None:
            domain.proc.stdin.close()


@dataclass
class _Run:
    spec: Run
    agent: str
    domain: ExecProcessDomain
    leader: psutil.Process
    pipe: _OutputPipe
    signals: UnitSignals
    ports: UnitPorts
    send_output: Callable[[str], Awaitable[None]]

    def stop_now(self, deadline: float) -> Stop | None:
        return poll_stop(
            now=self.ports.monotonic(),
            deadline=deadline,
            cancel_requested=self.signals.cancel_requested,
            shutdown_requested=self.signals.shutdown_requested,
        )

    async def forward(self) -> bool:
        text, full = self.pipe.pump()
        if text:
            await self.send_output(text)
        return full

    # meiva:note
    # Wait for the host's answer to `spawned`. A cancel or shutdown before it ends the unit
    # without its code ever running; a refusal (the host could not register the pid) is reported
    # as `exec_lost`, the run's infrastructure having failed it.
    async def gate(self) -> KilledBy | None:
        signals = self.signals
        while True:
            if signals.shutdown_requested or signals.cancel_requested:
                return KilledBy.CANCEL
            if signals.refused:
                return KilledBy.EXEC_LOST
            if signals.released:
                return None
            _ = await signals.changed.wait()
            signals.changed.clear()

    def open_gate(self) -> None:
        stdin = self.domain.proc.stdin
        if stdin is None:
            raise RuntimeError("a unit has no control pipe")
        # A unit that already died reads as a natural exit on the first beat.
        with contextlib.suppress(BrokenPipeError):
            _ = stdin.write(_RELEASE_BYTE)
            stdin.flush()

    async def poll(self) -> Stop | None:
        deadline = self.ports.monotonic() + self.spec.timeout_s
        while not _leader_exited(self.leader):
            full = await self.forward()
            stop = self.stop_now(deadline)
            if stop is Stop.CANCEL:
                self.domain.signal(signal.SIGINT)
                return stop
            if stop is not None:
                self.domain.signal(signal.SIGTERM)
                return stop
            if not full:
                await self.ports.asleep(POLL_INTERVAL_S)
        return None

    async def grace(self, stop: Stop) -> None:
        grace = SHUTDOWN_GRACE_S if stop is Stop.SHUTDOWN else KILL_GRACE_S
        deadline = self.ports.monotonic() + grace
        while not _leader_exited(self.leader):
            if self.ports.monotonic() >= deadline:
                _log.warning(
                    "unit %s of agent %s (pid %s) survived the %ss grace; killing its group",
                    self.spec.unit_id,
                    self.agent,
                    self.domain.proc.pid,
                    grace,
                )
                return
            _ = await self.forward()
            await self.ports.asleep(POLL_INTERVAL_S)

    async def drain(self) -> None:
        deadline = self.ports.monotonic() + OUTPUT_DRAIN_TIMEOUT_S
        while not self.pipe.closed:
            full = await self.forward()
            if self.pipe.closed:
                return
            if self.ports.monotonic() >= deadline:
                _log.warning(
                    "unit %s kept its output pipe open past its group kill; "
                    "a descendant outside the group holds it, so the rest is dropped",
                    self.spec.unit_id,
                )
                self.pipe.close()
                return
            if not full:
                await self.ports.asleep(0.01)


# meiva:note
# Run one unit to its end and return its `Exited`. `report_spawned` sends `spawned` to the host;
# `send_output` forwards output to the submitter and never raises. Any failure or cancellation of
# this coroutine still kills the group and reaps the leader before it propagates.
async def run_unit(
    spec: Run,
    *,
    agent: str,
    kind: UnitKind,
    config: ExecHostConfig,
    signals: UnitSignals,
    ports: UnitPorts,
    report_spawned: Callable[[int], Awaitable[None]],
    send_output: Callable[[str], Awaitable[None]],
) -> Exited:
    refusal = editable_guard(config)
    if refusal is not None:
        return Exited(spec.unit_id, None, KilledBy.NONE, start_error=refusal)
    try:
        proc, domain = ExecProcessDomain.launch_posix(
            list(unit_argv(kind, config.executable)),
            process_control=ports.process_control,
            cwd=spec.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=unit_environment(spec.env, cwd=Path(spec.cwd), source_root=config.source_root),
        )
    except OSError as error:
        message = f"exec subprocess could not be spawned: {error}"
        return Exited(
            spec.unit_id,
            None,
            KilledBy.NONE,
            start_error=StartError(StartErrorKind.SPAWN_FAILED, message),
        )
    stdout = proc.stdout
    if stdout is None:
        _close_domain(domain)
        raise RuntimeError("a unit has no output pipe")
    try:
        run = _Run(
            spec,
            agent,
            domain,
            psutil.Process(proc.pid),
            _OutputPipe(stdout),
            signals,
            ports,
            send_output,
        )
        await report_spawned(proc.pid)
        gated = await run.gate()
        if gated is not None:
            _close_domain(domain)
            run.pipe.close()
            return Exited(spec.unit_id, proc.returncode, gated)
        run.open_gate()
        stop = await run.poll()
        if stop is not None:
            await run.grace(stop)
        _close_domain(domain)
        await run.drain()
        return Exited(spec.unit_id, proc.returncode, killed_by(stop))
    except BaseException:
        _close_domain(domain)
        stdout.close()
        raise
