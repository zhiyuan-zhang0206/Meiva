"""The Meiva Harness stdio endpoint: read ARP frames, run one turn session, exit after drain."""

from __future__ import annotations

import asyncio
import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from base.agents.messages.inbound import ClaimedInbound, InboundPeer
from base.agents.questions.model import OpenQuestion
from base.clock import Clock
from base.clock.ids import new_uuid
from base.db.sqlite.write import write_transaction
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.providers.registry import build_model_catalog
from base.log import logger
from services.meiva_harness.launch_spec import HarnessLaunchSpec, dump_launch_spec, load_launch_spec
from services.meiva_harness.model import (
    BoundModel,
    HarnessModelUnavailableError,
    bind_harness_model,
)
from services.meiva_harness.protocol import (
    AcceptedFrame,
    ErrorFrame,
    InputFrame,
    InterruptFrame,
    LaunchableFrame,
    ResultFrame,
    dump_frame,
    parse_host_frame,
)
from services.meiva_harness.record import ensure_harness_schema
from services.meiva_harness.runtime import (
    DeliveredInput,
    HarnessOutcome,
    HarnessRuntime,
    build_slices,
)
from services.meiva_harness.stop import LocalStopAuthority

_SQLITE_TIMEOUT_S = 5.0


@dataclass(slots=True)
class _Pending:
    frames: deque[InputFrame] = field(default_factory=deque)
    questions: tuple[OpenQuestion, ...] = ()
    stop: LocalStopAuthority | None = None
    interrupt_before_start: bool = False


class _FrameOutput:
    def __init__(self, output: BinaryIO) -> None:
        self._output = output

    def send(self, frame: AcceptedFrame | ResultFrame | ErrorFrame) -> None:
        _ = self._output.write(dump_frame(frame))
        self._output.flush()


@dataclass(slots=True)
class _ReaderState:
    first: asyncio.Future[InputFrame | None]
    pending: _Pending

    async def consume(self, raw: bytes) -> None:
        frame: LaunchableFrame = parse_host_frame(raw)
        match frame:
            case InputFrame():
                self.pending.questions = frame.open_questions
                self.pending.frames.append(frame)
                if not self.first.done():
                    self.first.set_result(frame)
            case InterruptFrame():
                stop = self.pending.stop
                if stop is None:
                    self.pending.interrupt_before_start = True
                else:
                    stop.request_interrupt()


async def _read_loop(
    reader: asyncio.StreamReader, state: _ReaderState, errors: list[BaseException]
) -> None:
    try:
        while True:
            line = await reader.readline()
            if not line:
                if not state.first.done():
                    state.first.set_result(None)
                return
            if not line.strip():
                continue
            await state.consume(line)
    except asyncio.CancelledError:
        return
    except BaseException as error:
        errors.append(error)
        if not state.first.done():
            state.first.set_exception(error)
        else:
            stop = state.pending.stop
            if stop is not None:
                stop.request_interrupt()


async def open_stdin(stream: BinaryIO) -> tuple[asyncio.StreamReader, asyncio.BaseTransport]:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.connect_read_pipe(lambda: protocol, stream)
    return reader, transport


type ModelBinder = Callable[[HarnessLaunchSpec, AgentSlices, ModelCatalog], BoundModel]


def _prepare_runtime(
    spec: HarnessLaunchSpec,
    frame: InputFrame,
    *,
    clock: Clock,
    rng: random.Random,
    bind_model: ModelBinder | None,
    pending: _Pending,
    frames: _FrameOutput,
) -> HarnessRuntime | None:
    try:
        slices = build_slices(spec.settings)
        catalog = build_model_catalog(home=spec.meiva_home)
        binder = bind_harness_model if bind_model is None else bind_model
        bound = binder(spec, slices, catalog)
    except HarnessModelUnavailableError as error:
        frames.send(ErrorFrame(phase="before_accept", detail=str(error)))
        return None
    except (OSError, ValueError, KeyError, TypeError) as error:
        frames.send(ErrorFrame(phase="before_accept", detail=f"{type(error).__name__}: {error}"))
        return None
    if not spec.workspace.is_dir():
        frames.send(
            ErrorFrame(
                phase="before_accept",
                detail=f"Meiva harness workspace is missing: {spec.workspace}",
            )
        )
        return None
    try:
        with write_transaction(
            spec.database, darwin=spec.darwin, timeout_s=_SQLITE_TIMEOUT_S
        ) as conn:
            ensure_harness_schema(conn)
    except (OSError, ValueError) as error:
        frames.send(ErrorFrame(phase="before_accept", detail=f"harness database: {error}"))
        return None
    generation, lease_id = new_uuid(rng), new_uuid(rng)
    stop = LocalStopAuthority(spec.thread_id, generation, lease_id, frame.claimed_at, clock)
    pending.stop = stop
    if pending.interrupt_before_start:
        stop.request_interrupt()

    def claim() -> list[DeliveredInput]:
        batch: list[DeliveredInput] = []
        while pending.frames:
            item = pending.frames.popleft()
            batch.append(DeliveredInput(item, _claimed(item, spec)))
        return batch

    return HarnessRuntime(
        spec,
        clock=clock,
        catalog=catalog,
        slices=slices,
        llm=bound.llm,
        provider_keys=bound.provider_keys,
        rng=rng,
        first=frame,
        claim_provider=claim,
        questions_provider=lambda: pending.questions,
        stop_authority=stop,
    )


async def _run_runtime(runtime: HarnessRuntime, frames: _FrameOutput) -> int:
    try:
        outcome = await runtime.run()
    except asyncio.CancelledError:
        raise
    except BaseException as error:
        logger.opt(exception=error).error("Meiva harness turn failed")
        frames.send(ErrorFrame(phase="after_accept", detail=_detail(error)))
        return 1
    _send_outcome(frames, outcome)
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
    """Serve one launch spec over the given frame reader and output stream."""
    frames = _FrameOutput(output)
    loop = asyncio.get_running_loop()
    first: asyncio.Future[InputFrame | None] = loop.create_future()
    pending = _Pending()
    state = _ReaderState(first, pending)
    errors: list[BaseException] = []
    code = 0
    async with asyncio.TaskGroup() as tasks:
        reader_task = tasks.create_task(
            _read_loop(reader, state, errors), name="meiva-harness-stdin"
        )
        try:
            frame = await first
            if frame is not None:
                runtime = _prepare_runtime(
                    spec,
                    frame,
                    clock=clock,
                    rng=rng,
                    bind_model=bind_model,
                    pending=pending,
                    frames=frames,
                )
                if runtime is not None:
                    frames.send(AcceptedFrame(input_keys=(frame.input_key,)))
                    code = await _run_runtime(runtime, frames)
        finally:
            _ = reader_task.cancel()
    if errors:
        logger.warning("Meiva harness stdin reader stopped: {}", type(errors[0]).__name__)
    return code


def _claimed(frame: InputFrame, spec: HarnessLaunchSpec) -> ClaimedInbound:
    peer = None
    if frame.peer is not None:
        peer = InboundPeer(frame.peer.alias, frame.peer.label, frame.peer.schedule_id)
    return ClaimedInbound(
        frame.inbox_id,
        spec.thread_id,
        frame.text,
        frame.kind,
        frame.source,
        created_at=frame.created_at,
        claimed_at=frame.claimed_at,
        peer=peer,
        attachment_notice=frame.attachment_notice,
    )


def _detail(error: BaseException) -> str:
    text = f"{type(error).__name__}: {error}".strip()
    return text if text else type(error).__name__


def _send_outcome(frames: _FrameOutput, outcome: HarnessOutcome) -> None:
    frames.send(
        ResultFrame(
            status=outcome.status,
            checkpoint_id=outcome.checkpoint_id,
            inbox_id=outcome.inbox_id,
            turn=outcome.turn,
            input_keys=outcome.input_keys,
            detail=outcome.detail,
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
