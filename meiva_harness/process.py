"""The Meiva Harness stdio endpoint and its resident session loop."""

from __future__ import annotations

import asyncio
import os
import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import BinaryIO

from base.agents.messages.envelope import wrap_inbound
from base.agents.messages.inbound import ClaimedInbound, InboundKind, InboundPeer, InterruptReason
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.arp.commands import HarnessInput, SteerCommand
from base.api_contracts.harness.arp.events import (
    AckSignal,
    ArpEvent,
    CompactionFailed,
    ContextCompacted,
    ContextUsage,
    InputInContext,
    InputLost,
    InputReceived,
    InputRejected,
    ModelCallFinished,
    SessionFailed,
    SessionStarted,
    StreamEnd,
    StreamEndReason,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.api_contracts.harness.arp.jsonl import (
    MAX_HARNESS_FRAME_BYTES,
    ArpCommand,
    CallUsage,
    CompactFrame,
    InboundPeerFrame,
    InputMember,
    InterruptFrame,
    MeivaPrompt,
    dump_event,
    parse_command,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.api_contracts.harness.values import OpenQuestion
from base.clock import Clock
from base.host.env.agent_slices import AgentSlices
from base.lm.usage.recording import CallRecorder
from base.log import logger
from base.paths.private_dir import ensure_private_dir
from meiva_harness.agent.runtime.stop import LocalStopAuthority
from meiva_harness.history.live_events import MessageEvents
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.hosted_model import BoundModel, bind_harness_model
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.record_wire import call_journal_path, database_path, read_committed_turn
from meiva_harness.runtime import (
    DeliveredInput,
    HarnessOutcome,
    HarnessRuntime,
    build_slices,
    harness_environment,
)
from meiva_harness.storage.call_journal import CallJournal
from meiva_harness.storage.schema import MEIVA_HARNESS_DB

_SQLITE_TIMEOUT_S = 5.0
_GENERATION = 1


class _FrameOutput:
    def __init__(self, output: BinaryIO) -> None:
        self._output = output

    def send(self, event: ArpEvent) -> None:
        _ = self._output.write(dump_event(event))
        self._output.flush()


@dataclass(slots=True)
class _Command:
    first: MeivaPrompt | CompactFrame
    stop: LocalStopAuthority
    turn_id: str | None
    frames: deque[tuple[str, MeivaPrompt]] = field(default_factory=deque)
    offered: list[str] = field(default_factory=list)
    questions: tuple[OpenQuestion, ...] = ()

    def add(self, key: str, prompt: MeivaPrompt) -> None:
        self.questions = prompt.open_questions
        self.frames.append((key, prompt))
        self.offered.append(key)


class _Connection:
    def __init__(self, spec: HarnessLaunchSpec, clock: Clock, output: _FrameOutput) -> None:
        self._agent = spec.agent
        self._clock = clock
        self._output = output
        self.wake = asyncio.Event()
        self.active: _Command | None = None
        self.eof = False
        self.error: asyncio.Future[Exception] = asyncio.get_running_loop().create_future()

    def consume(self, command: ArpCommand) -> None:
        match command:
            case HarnessInput(key=key, prompt=MeivaPrompt() as prompt):
                if self.active is None:
                    self._open(prompt, turn_id=key).add(key, prompt)
                else:
                    self._output.send(InputRejected(key, "Meiva Harness is busy", _GENERATION))
            case CompactFrame():
                if self.active is None:
                    _ = self._open(command, turn_id=None)
                else:
                    self._output.send(CompactionFailed(command.command_id, "Meiva Harness is busy"))
            case SteerCommand(input=HarnessInput(key=key, prompt=MeivaPrompt() as prompt)):
                active = self.active
                if (
                    active is None
                    or active.turn_id != command.turn_id
                    or command.generation != _GENERATION
                ):
                    self._output.send(
                        InputRejected(key, "The selected turn is no longer active", _GENERATION)
                    )
                else:
                    active.add(key, prompt)
                    self._output.send(InputReceived(key, AckSignal.STRONG, _GENERATION))
            case InterruptFrame():
                if self.active is not None and self.active.turn_id == command.turn_id:
                    self.active.stop.request_interrupt()
            case _:
                raise ValueError("Meiva Harness requires a Meiva prompt for delivery")

    def _open(self, prompt: MeivaPrompt | CompactFrame, *, turn_id: str | None) -> _Command:
        command = _Command(
            prompt,
            LocalStopAuthority(self._agent, prompt.claimed_at, self._clock),
            turn_id,
            questions=prompt.open_questions,
        )
        self.active = command
        self.wake.set()
        return command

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
                connection.consume(parse_command(line))
        connection.stdin_eof()
    except Exception as error:
        connection.error.set_result(error)
        connection.wake.set()


async def open_stdin(stream: BinaryIO) -> tuple[asyncio.StreamReader, asyncio.BaseTransport]:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_HARNESS_FRAME_BYTES)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.connect_read_pipe(lambda: protocol, stream)
    return reader, transport


# meiva:note
# Every model call of the session ends here, from whichever thread it finished on. The event books it
# now; the journal keeps it for a Host that was gone. Each is enough on its own, and the Host books a
# call id once, so a failed journal write does not cost the turn its paid answer.
class _SessionCalls:
    def __init__(self, journal: CallJournal, output: _FrameOutput) -> None:
        self._journal = journal
        self._output = output
        self.command: _Command | None = None

    def record(self, call: CallUsage) -> None:
        command = self.command
        if command is not None and isinstance(command.first, MeivaPrompt):
            call = call.model_copy(update={"inbox_id": command.first.inbox_id})
        try:
            self._journal.record(call, None if command is None else command.turn_id)
        except (OSError, SQLiteError):
            logger.opt(exception=True).error("Model call {} was not journaled", call.call_id)
        self._output.send(ModelCallFinished(call))


type ModelBinder = Callable[[HarnessLaunchSpec, AgentSlices, ModelCatalog], BoundModel]


@dataclass(frozen=True, slots=True)
class _Resources:
    spec: HarnessLaunchSpec
    executable: Path
    clock: Clock
    rng: random.Random
    model: BoundModel
    slices: AgentSlices
    catalog: ModelCatalog
    calls: _SessionCalls

    def runtime(self, command: _Command, output: _FrameOutput) -> HarnessRuntime:
        def claim() -> list[DeliveredInput]:
            batch: list[DeliveredInput] = []
            while command.frames:
                key, prompt = command.frames.popleft()
                batch.append(DeliveredInput(key, _claimed(prompt, self.spec, timestamps)))
            if command.turn_id is not None:
                for delivered in batch:
                    output.send(InputInContext(delivered.key, command.turn_id, _GENERATION))
            return batch

        timestamps = TimestampPolicy.from_clock(
            self.clock, timestamps_enabled=self.slices.read("general", "message_timestamps")
        )
        turn_id = command.turn_id
        observer = None if turn_id is None else MessageEvents(turn_id, output.send)
        return HarnessRuntime(
            self.spec,
            executable=self.executable,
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
            observer=observer,
        )


def _prepare(
    spec: HarnessLaunchSpec,
    executable: Path,
    clock: Clock,
    rng: random.Random,
    bind_model: ModelBinder,
    output: _FrameOutput,
) -> _Resources:
    slices = build_slices(spec.settings)
    journal = CallJournal(call_journal_path(spec.meiva_home, spec.agent), spec.darwin)
    calls = _SessionCalls(journal, output)
    catalog = build_model_catalog(home=spec.meiva_home).recording(CallRecorder(calls.record, rng))
    model = bind_model(spec, slices, catalog)
    if not spec.workspace.is_dir():
        raise ValueError(f"Meiva harness workspace is missing: {spec.workspace}")
    database = database_path(spec.meiva_home, spec.agent)
    for directory in reversed(database.parents[:4]):
        _ = ensure_private_dir(directory)
    MEIVA_HARNESS_DB.ensure(database, darwin=spec.darwin, timeout_s=_SQLITE_TIMEOUT_S)
    journal.ensure()
    return _Resources(spec, executable, clock, rng, model, slices, catalog, calls)


async def _graph_result(runtime: HarnessRuntime) -> HarnessOutcome | Exception:
    try:
        return await runtime.run()
    except Exception as error:
        return error


async def _run_command(
    connection: _Connection, resources: _Resources, command: _Command, output: _FrameOutput
) -> HarnessOutcome:
    resources.calls.command = command
    if command.turn_id is not None:
        output.send(TurnStarted(command.turn_id, TurnOrigin.INPUT, (command.turn_id,), _GENERATION))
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
                SessionFailed(
                    _detail(connection.error.result()),
                    StreamEnd(StreamEndReason.PROTOCOL_ERROR, _GENERATION),
                )
            )
            return 2
        if command is None:
            return 0
        if resources is None:
            try:
                resources = prepare()
            except Exception as error:
                output.send(
                    SessionFailed(
                        str(error) or _detail(error),
                        StreamEnd(StreamEndReason.CONFIGURATION_ERROR, _GENERATION),
                    )
                )
                return 1
        if command.turn_id is not None:
            output.send(InputReceived(command.turn_id, AckSignal.STRONG, _GENERATION))
        try:
            result = await _run_command(connection, resources, command, output)
            _send_outcome(output, command, result, resources)
        except Exception as error:
            logger.opt(exception=True).error("Meiva Harness session failed")
            reason = (
                StreamEndReason.PROTOCOL_ERROR
                if connection.error.done()
                else StreamEndReason.PROCESS_ERROR
            )
            output.send(SessionFailed(_detail(error), StreamEnd(reason, _GENERATION)))
            return 2 if connection.error.done() else 1
        connection.active = None
        if connection.eof:
            return 0


async def run_harness(
    spec: HarnessLaunchSpec,
    *,
    executable: Path,
    clock: Clock,
    rng: random.Random,
    reader: asyncio.StreamReader,
    output: BinaryIO,
    bind_model: ModelBinder | None = None,
) -> int:
    """Serve a resident session over the given frame reader and output stream."""
    frames = _FrameOutput(output)

    def prepare() -> _Resources:
        return _prepare(spec, executable, clock, rng, bind_model or bind_harness_model, frames)

    frames.send(
        SessionStarted(
            spec.thread_id,
            spec.model,
            str(spec.workspace),
            resumed=database_path(spec.meiva_home, spec.agent).is_file(),
        )
    )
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
    frame: MeivaPrompt, spec: HarnessLaunchSpec, timestamps: TimestampPolicy
) -> ClaimedInbound:
    text = "\n\n".join((frame.text, *(_wrapped(item, timestamps) for item in frame.followers)))
    return ClaimedInbound(
        frame.inbox_id,
        spec.agent,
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


def _send_outcome(
    output: _FrameOutput, command: _Command, outcome: HarnessOutcome, resources: _Resources
) -> None:
    first = command.first
    spec = resources.spec
    if isinstance(first, CompactFrame):
        if outcome.used_tokens is not None:
            output.send(
                ContextUsage(
                    outcome.used_tokens,
                    resources.catalog.context_windows.get(spec.model),
                    generation=_GENERATION,
                )
            )
        if outcome.detail is None:
            output.send(ContextCompacted(command_id=first.command_id))
        else:
            output.send(CompactionFailed(first.command_id, outcome.detail))
        return
    with MEIVA_HARNESS_DB.read(
        database_path(spec.meiva_home, spec.agent), timeout_s=_SQLITE_TIMEOUT_S
    ) as conn:
        committed = read_committed_turn(conn, spec.thread_id, outcome.checkpoint_id)
    turn_id = command.turn_id
    if turn_id is None or committed is None or committed.input_keys != outcome.input_keys:
        raise ValueError("Final checkpoint does not confirm the settled inputs")
    if committed.context is not None:
        output.send(
            ContextUsage(
                committed.context.used_tokens,
                committed.context.window_tokens,
                turn_id,
                _GENERATION,
            )
        )
    for key in command.offered:
        if key not in committed.input_keys:
            output.send(InputLost(key, _GENERATION))
    output.send(
        TurnCompleted(
            turn_id=turn_id,
            session_id=committed.ref.session_id,
            text=committed.reply or "",
            subtype=committed.status,
            is_error=committed.status == "failed",
            interrupted=committed.status == "interrupted",
            stop_reason=outcome.detail,
            num_turns=1,
            duration_ms=0,
            usage=Usage(),
            cost_usd=None,
            cumulative_cost_usd=None,
            permission_denials=(),
            generation=_GENERATION,
            committed=committed,
        )
    )


class LaunchSpecError(ValueError):
    """The launch spec file is missing, malformed or names unusable inputs."""


def load_launch_spec(path: Path) -> HarnessLaunchSpec:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise LaunchSpecError(f"cannot read launch spec {path}: {exc}") from exc
    try:
        return HarnessLaunchSpec.model_validate_json(raw)
    except ValueError as exc:
        raise LaunchSpecError(f"invalid launch spec {path}: {exc}") from exc


async def serve_spec(
    spec_path: Path,
    *,
    executable: Path,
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
            executable=executable,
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
