"""The Meiva Harness stdio endpoint and its resident session loop."""

from __future__ import annotations

import asyncio
import os
import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from base.agents.messages.envelope import wrap_inbound
from base.agents.messages.inbound import ClaimedInbound, InboundKind, InboundPeer, InterruptReason
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.questions.model import OpenQuestion
from base.clock import Clock
from base.db.sqlite.write import write_transaction
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.providers.registry import build_model_catalog
from base.log import logger
from services.meiva_harness.launch_spec import HarnessLaunchSpec, dump_launch_spec, load_launch_spec
from services.meiva_harness.message_events import MessageEvents
from services.meiva_harness.model import BoundModel, bind_harness_model
from services.meiva_harness.protocol import (
    AcceptedFrame,
    ClaimedFrame,
    CompactedFrame,
    CompactFrame,
    ErrorFrame,
    HarnessFrame,
    InboundPeerFrame,
    InputFrame,
    InputMember,
    InterruptFrame,
    LaunchableFrame,
    ReadyFrame,
    RejectedFrame,
    ResultFrame,
    StartedFrame,
    SteerFrame,
    dump_frame,
    parse_host_frame,
)
from services.meiva_harness.record import ensure_harness_schema
from services.meiva_harness.runtime import (
    DeliveredInput,
    HarnessOutcome,
    HarnessRuntime,
    build_slices,
    harness_environment,
)
from services.meiva_harness.stop import LocalStopAuthority

_SQLITE_TIMEOUT_S = 5.0


class _FrameOutput:
    def __init__(self, output: BinaryIO) -> None:
        self._output = output

    def send(self, frame: HarnessFrame) -> None:
        _ = self._output.write(dump_frame(frame))
        self._output.flush()


@dataclass(slots=True)
class _Command:
    first: InputFrame | CompactFrame
    stop: LocalStopAuthority
    frames: deque[InputFrame] = field(default_factory=deque)
    offered: list[str] = field(default_factory=list)
    questions: tuple[OpenQuestion, ...] = ()

    @property
    def turn_id(self) -> str | None:
        return self.first.input_key if isinstance(self.first, InputFrame) else None

    def add(self, frame: InputFrame) -> None:
        self.questions = frame.open_questions
        self.frames.append(frame)
        self.offered.append(frame.input_key)


class _Connection:
    def __init__(self, spec: HarnessLaunchSpec, clock: Clock, output: _FrameOutput) -> None:
        self._thread = spec.thread_id
        self._clock = clock
        self._output = output
        self.wake = asyncio.Event()
        self.active: _Command | None = None
        self.eof = False
        self.error: asyncio.Future[Exception] = asyncio.get_running_loop().create_future()

    def consume(self, frame: LaunchableFrame) -> None:
        match frame:
            case InputFrame() | CompactFrame():
                self._open(frame)
            case SteerFrame():
                command = self.active
                if command is None or command.turn_id != frame.turn_id:
                    self._reject(frame.input, "The selected turn is no longer active")
                else:
                    command.add(frame.input)
                    self._output.send(AcceptedFrame(input_keys=(frame.input.input_key,)))
            case InterruptFrame():
                command = self.active
                if command is not None and command.turn_id == frame.turn_id:
                    command.stop.request_interrupt()

    def _open(self, frame: InputFrame | CompactFrame) -> None:
        if self.active is not None:
            if isinstance(frame, InputFrame):
                self._reject(frame, "Meiva Harness is busy")
            else:
                self._output.send(
                    CompactedFrame(command_id=frame.command_id, error="Meiva Harness is busy")
                )
            return
        command = _Command(
            frame,
            LocalStopAuthority(self._thread, frame.claimed_at, self._clock),
            questions=frame.open_questions,
        )
        self.active = command
        if isinstance(frame, InputFrame):
            command.add(frame)
        self.wake.set()

    def _reject(self, frame: InputFrame, detail: str) -> None:
        self._output.send(RejectedFrame(input_key=frame.input_key, detail=detail))

    def stdin_eof(self) -> None:
        self.eof = True
        if self.active is not None:
            self.active.stop.request_interrupt(
                reason=InterruptReason.SYSTEM, source="system:stdin_eof"
            )
        self.wake.set()


async def _read_loop(reader: asyncio.StreamReader, connection: _Connection) -> None:
    try:
        while line := await reader.readline():
            if line.strip():
                connection.consume(parse_host_frame(line))
        connection.stdin_eof()
    except Exception as error:
        connection.error.set_result(error)
        connection.wake.set()


async def open_stdin(stream: BinaryIO) -> tuple[asyncio.StreamReader, asyncio.BaseTransport]:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.connect_read_pipe(lambda: protocol, stream)
    return reader, transport


type ModelBinder = Callable[[HarnessLaunchSpec, AgentSlices, ModelCatalog], BoundModel]


@dataclass(frozen=True, slots=True)
class _Resources:
    spec: HarnessLaunchSpec
    clock: Clock
    rng: random.Random
    model: BoundModel
    slices: AgentSlices
    catalog: ModelCatalog

    def runtime(self, command: _Command, output: _FrameOutput) -> HarnessRuntime:
        def claim() -> list[DeliveredInput]:
            batch: list[DeliveredInput] = []
            while command.frames:
                item = command.frames.popleft()
                batch.append(DeliveredInput(item, _claimed(item, self.spec, timestamps)))
            if batch and command.turn_id is not None:
                output.send(
                    ClaimedFrame(
                        turn_id=command.turn_id,
                        input_keys=tuple(item.frame.input_key for item in batch),
                    )
                )
            return batch

        timestamps = TimestampPolicy.from_clock(
            self.clock, timestamps_enabled=self.slices.read("general", "message_timestamps")
        )
        turn_id = command.turn_id
        observer = None if turn_id is None else MessageEvents(turn_id, output.send)
        return HarnessRuntime(
            self.spec,
            clock=self.clock,
            catalog=self.catalog,
            slices=self.slices,
            llm=self.model.llm,
            provider_keys=self.model.provider_keys,
            rng=self.rng,
            first=command.first,
            claim_provider=claim,
            questions_provider=lambda: command.questions,
            stop_authority=command.stop,
            observe_message=None if observer is None else observer.observe,
        )


def _prepare(
    spec: HarnessLaunchSpec, clock: Clock, rng: random.Random, bind_model: ModelBinder
) -> _Resources:
    slices = build_slices(spec.settings)
    catalog = build_model_catalog(home=spec.meiva_home)
    model = bind_model(spec, slices, catalog)
    if not spec.workspace.is_dir():
        raise ValueError(f"Meiva harness workspace is missing: {spec.workspace}")
    with write_transaction(spec.database, darwin=spec.darwin, timeout_s=_SQLITE_TIMEOUT_S) as conn:
        ensure_harness_schema(conn)
    return _Resources(spec, clock, rng, model, slices, catalog)


async def _graph_result(runtime: HarnessRuntime) -> HarnessOutcome | Exception:
    try:
        return await runtime.run()
    except Exception as error:
        return error


async def _run_command(
    connection: _Connection, resources: _Resources, command: _Command, output: _FrameOutput
) -> HarnessOutcome:
    if command.turn_id is not None:
        output.send(StartedFrame(turn_id=command.turn_id))
    async with asyncio.TaskGroup() as tasks:
        graph = tasks.create_task(
            _graph_result(resources.runtime(command, output)), name="meiva-harness-graph"
        )
        done, _ = await asyncio.wait({graph, connection.error}, return_when=asyncio.FIRST_COMPLETED)
        protocol_error = connection.error.result() if connection.error in done else None
        if protocol_error is not None:
            _ = graph.cancel()
    if protocol_error is not None:
        raise protocol_error
    result = graph.result()
    if isinstance(result, Exception):
        raise result
    return result


async def _serve_commands(
    connection: _Connection, prepare: Callable[[], _Resources], output: _FrameOutput
) -> int:
    resources: _Resources | None = None
    while True:
        _ = await connection.wake.wait()
        connection.wake.clear()
        command = connection.active
        if connection.error.done():
            output.send(
                ErrorFrame(phase="before_accept", detail=_detail(connection.error.result()))
            )
            return 2
        if command is None:
            return 0
        if resources is None:
            try:
                resources = prepare()
            except Exception as error:
                output.send(ErrorFrame(phase="before_accept", detail=str(error) or _detail(error)))
                return 1
        if isinstance(command.first, InputFrame):
            output.send(AcceptedFrame(input_keys=(command.first.input_key,)))
        try:
            result = await _run_command(connection, resources, command, output)
        except Exception as error:
            logger.opt(exception=True).error("Meiva Harness session failed")
            output.send(ErrorFrame(phase="after_accept", detail=_detail(error)))
            return 2 if connection.error.done() else 1
        connection.active = None
        _send_outcome(output, command, result)
        if connection.eof:
            return 0


async def run_harness(
    spec: HarnessLaunchSpec,
    *,
    clock: Clock,
    rng: random.Random,
    reader: asyncio.StreamReader,
    output: BinaryIO,
    bind_model: ModelBinder | None = None,
) -> int:
    """Serve a resident session over the given frame reader and output stream."""
    frames = _FrameOutput(output)

    def prepare() -> _Resources:
        return _prepare(spec, clock, rng, bind_model or bind_harness_model)

    frames.send(ReadyFrame(thread_id=spec.thread_id))
    connection = _Connection(spec, clock, frames)
    async with asyncio.TaskGroup() as group:
        reader_task = group.create_task(_read_loop(reader, connection), name="meiva-harness-stdin")
        try:
            return await _serve_commands(connection, prepare, frames)
        finally:
            _ = reader_task.cancel()


def _peer(frame: InboundPeerFrame | None) -> InboundPeer | None:
    return None if frame is None else InboundPeer(frame.alias, frame.label, frame.schedule_id)


def _wrapped(member: InputMember, timestamps: TimestampPolicy) -> str:
    notice = member.attachment_notice
    body = member.text if notice is None else f"{member.text}\n\n{notice}"
    return wrap_inbound(
        body,
        member.source,
        inputs=timestamps,
        created_at=member.created_at,
        peer=_peer(member.peer),
    )


def _claimed(
    frame: InputFrame, spec: HarnessLaunchSpec, timestamps: TimestampPolicy
) -> ClaimedInbound:
    text = "\n\n".join((frame.text, *(_wrapped(item, timestamps) for item in frame.followers)))
    return ClaimedInbound(
        frame.inbox_id,
        spec.thread_id,
        text,
        InboundKind.CHAT.value,
        frame.source,
        created_at=frame.created_at,
        claimed_at=frame.claimed_at,
        peer=_peer(frame.peer),
        attachment_notice=frame.attachment_notice,
    )


def _detail(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}".strip()


def _send_outcome(output: _FrameOutput, command: _Command, outcome: HarnessOutcome) -> None:
    first = command.first
    if isinstance(first, CompactFrame):
        output.send(
            CompactedFrame(
                command_id=first.command_id, error=outcome.detail, used_tokens=outcome.used_tokens
            )
        )
        return
    output.send(
        ResultFrame(
            turn_id=first.input_key,
            status=outcome.status,
            checkpoint_id=outcome.checkpoint_id,
            inbox_id=first.inbox_id,
            turn=outcome.turn,
            input_keys=outcome.input_keys,
            lost_keys=tuple(key for key in command.offered if key not in outcome.input_keys),
            detail=outcome.detail,
            used_tokens=outcome.used_tokens,
        )
    )


async def serve_spec(
    spec_path: Path,
    *,
    clock: Clock,
    rng: random.Random,
    stdin: BinaryIO,
    stdout: BinaryIO,
) -> int:
    try:
        spec = load_launch_spec(spec_path)
    except ValueError as error:
        logger.error("Meiva harness launch spec refused: {}", error)
        return 2
    os.environ.update(harness_environment(spec))
    reader, transport = await open_stdin(stdin)
    try:
        return await run_harness(
            spec,
            clock=clock,
            rng=rng,
            reader=reader,
            output=stdout,
        )
    finally:
        transport.close()


__all__ = [
    "dump_launch_spec",
    "load_launch_spec",
    "open_stdin",
    "run_harness",
    "serve_spec",
]
