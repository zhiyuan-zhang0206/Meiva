"""The Meiva Harness stdio endpoint and its resident session loop."""

from __future__ import annotations

import asyncio
import os
import random
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import BinaryIO

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage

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
    SessionClosed,
    SessionFailed,
    SessionStarted,
    StreamEnd,
    StreamEndReason,
    TurnCompleted,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.api_contracts.harness.arp.jsonl import (
    MAX_HARNESS_FRAME_BYTES,
    ArpCommand,
    CallUsage,
    CommittedTurn,
    CompactFrame,
    InboundPeerFrame,
    InputMember,
    InterruptFrame,
    MeivaPrompt,
    parse_command,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.api_contracts.harness.values import NoteTag, OpenQuestion
from base.clock import Clock
from base.db.sqlite.schema import SchemaVersionError
from base.host.env.agent_slices import AgentSlices
from base.lm.system_note import SYSTEM_NOTE_LEAD, SYSTEM_NOTE_TRAIL, has_standing_context
from base.lm.usage.recording import CallRecorder
from base.log import logger
from base.paths.private_dir import ensure_private_dir
from meiva_harness.agent.llm.failure_text import model_failure_text
from meiva_harness.agent.runtime.stop import LocalStopAuthority
from meiva_harness.frame_output import FrameOutput, write_stream
from meiva_harness.history.live_events import MessageEvents
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.hosted_model import bind_harness_model
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.messages.kwargs import read_meiva_kwargs
from meiva_harness.record_wire import call_journal_path, database_path, read_committed_turn
from meiva_harness.runtime import (
    DeliveredInput,
    HarnessOutcome,
    HarnessRuntime,
    build_slices,
    checkpoint_messages,
    harness_environment,
)
from meiva_harness.storage.call_journal import CallJournal
from meiva_harness.storage.schema import MEIVA_HARNESS_DB

_SQLITE_TIMEOUT_S = 5.0
_GENERATION = 1


def _standing_parts(text: str) -> tuple[str | None, str]:
    """Separate the standing snapshot from recall and handoff notes in the same offer."""
    remaining = text
    earlier: list[str] = []
    while remaining.startswith(SYSTEM_NOTE_LEAD):
        body, end, remaining = remaining[len(SYSTEM_NOTE_LEAD) :].partition(SYSTEM_NOTE_TRAIL)
        if not end:
            break
        note = f"{SYSTEM_NOTE_LEAD}{body}{end}"
        remaining = remaining.lstrip()
        if has_standing_context(note):
            return note, "\n\n".join(filter(None, (*earlier, remaining)))
        earlier.append(note)
    return None, text


@dataclass(slots=True)
class _Command:
    first: MeivaPrompt | CompactFrame
    stop: LocalStopAuthority
    turn_id: str | None
    frames: deque[HarnessInput] = field(default_factory=deque[HarnessInput])
    offered: list[str] = field(default_factory=list)
    questions: tuple[OpenQuestion, ...] = ()
    # The window was compacted in this turn and has not been given its standing context again.
    compacted: bool = False
    settling: bool = False

    def add(self, entry: HarnessInput) -> None:
        if entry.prompt is not None:
            self.questions = entry.prompt.open_questions
        self.frames.append(entry)
        self.offered.append(entry.key)

    def interrupt(
        self, *, reason: InterruptReason = InterruptReason.USER, source: str = "user"
    ) -> None:
        self.stop.request_interrupt(reason=reason, source=source)

    def take(self, *, ending: bool) -> list[HarnessInput]:
        """The inputs that arrived. A turn that is ending takes no note: only a message continues it."""
        if ending and all(entry.prompt is None for entry in self.frames):
            return []
        # A note is about the window, so it is read before the messages that arrived with it.
        taken = sorted(self.frames, key=lambda entry: entry.prompt is not None)
        self.frames.clear()
        for entry in taken:
            if entry.prompt is None:
                self.offered.remove(entry.key)
        return taken


class _Connection:
    def __init__(self, spec: HarnessLaunchSpec, clock: Clock, output: FrameOutput) -> None:
        self._agent = spec.agent
        self._clock = clock
        self._output = output
        self.wake = asyncio.Event()
        self.active: _Command | None = None
        self.standing: str | None = None
        self.window_standing: str | None = None
        self.eof = False
        self.error: asyncio.Future[Exception] = asyncio.get_running_loop().create_future()

    def consume(self, command: ArpCommand) -> None:
        match command:
            case HarnessInput(key=key, prompt=MeivaPrompt() as prompt) as entry:
                if self.active is None:
                    self._add(self._open(prompt, turn_id=key), entry)
                else:
                    self._output.receipt(InputRejected(key, "Meiva Harness is busy", _GENERATION))
            case CompactFrame():
                if self.active is None:
                    _ = self._open(command, turn_id=None)
                else:
                    self._output.receipt(
                        CompactionFailed(command.command_id, "Meiva Harness is busy")
                    )
            case SteerCommand(input=HarnessInput(key=key) as entry):
                active = self.active
                if (
                    active is None
                    or active.settling
                    or active.turn_id != command.turn_id
                    or command.generation != _GENERATION
                ):
                    self._output.receipt(
                        InputRejected(key, "The selected turn is no longer active", _GENERATION)
                    )
                else:
                    self._output.receipt(InputReceived(key, AckSignal.STRONG, _GENERATION))
                    self._add(active, entry)
            case InterruptFrame():
                if self.active is not None and self.active.turn_id == command.turn_id:
                    self.active.interrupt()
            case _:
                raise ValueError("Meiva Harness requires a Meiva prompt for delivery")

    def _add(self, command: _Command, entry: HarnessInput) -> None:
        note, _ = _standing_parts(entry.text)
        if note is not None:
            self.standing = note
        command.add(entry)

    def context_input(self, entry: HarnessInput, spec: HarnessLaunchSpec) -> DeliveredInput | None:
        text = entry.text
        standing, lead = _standing_parts(text)
        if standing is not None:
            if standing == self.window_standing:
                text = lead
            else:
                self.window_standing = standing
        return DeliveredInput(entry.key, _context(text, spec)) if text else None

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
            self.active.interrupt(reason=InterruptReason.SYSTEM, source="system:stdin_eof")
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
    def __init__(self, journal: CallJournal, output: FrameOutput) -> None:
        self._journal = journal
        self._output = output
        self.command: _Command | None = None

    def record(self, call: CallUsage) -> None:
        command = self.command
        if command is not None and isinstance(command.first, MeivaPrompt):
            call = call.model_copy(update={"inbox_id": command.first.inbox_id})
        try:
            self._journal.record(call, None if command is None else command.turn_id)
        except (OSError, SQLiteError, SchemaVersionError):
            logger.opt(exception=True).error("Model call {} was not journaled", call.call_id)
        with suppress(BrokenPipeError):
            self._output.send_from_worker(ModelCallFinished(call))


type ModelBinder = Callable[[HarnessLaunchSpec, AgentSlices, ModelCatalog], BaseChatModel]


@dataclass(frozen=True, slots=True)
class _Resources:
    spec: HarnessLaunchSpec
    executable: Path
    clock: Clock
    rng: random.Random
    llm: BaseChatModel
    slices: AgentSlices
    catalog: ModelCatalog
    calls: _SessionCalls

    def runtime(
        self, connection: _Connection, command: _Command, output: FrameOutput
    ) -> HarnessRuntime:
        turn_id = command.turn_id

        async def claim(*, ending: bool) -> list[DeliveredInput]:
            taken = command.take(ending=ending)
            batch: list[DeliveredInput] = []
            if command.compacted and turn_id is not None:
                command.compacted = False
                connection.window_standing = None
                await output.send(ContextCompacted(turn_id=turn_id))
                standing = connection.standing
                if (
                    standing
                    and (not ending or taken)
                    and not any(has_standing_context(entry.text) for entry in taken)
                ):
                    connection.window_standing = standing
                    batch.append(DeliveredInput(turn_id, _context(standing, self.spec)))
            for entry in taken:
                context = connection.context_input(entry, self.spec)
                if context is not None:
                    batch.append(context)
                if entry.prompt is not None:
                    claimed = _claimed(entry.prompt, self.spec, timestamps)
                    batch.append(DeliveredInput(entry.key, claimed))
                if turn_id is not None:
                    await output.send(InputInContext(entry.key, turn_id, _GENERATION))
            return batch

        def compacted() -> None:
            # A compact command reports its own completion.
            command.compacted = turn_id is not None

        timestamps = TimestampPolicy.from_clock(
            self.clock, timestamps_enabled=self.slices.read("general", "message_timestamps")
        )
        observer = None if turn_id is None else MessageEvents(turn_id, output.preview)
        return HarnessRuntime(
            self.spec,
            executable=self.executable,
            clock=self.clock,
            catalog=self.catalog,
            slices=self.slices,
            llm=self.llm,
            rng=self.rng,
            first=command.first,
            claim_provider=claim,
            questions_provider=lambda: command.questions,
            stop_authority=command.stop,
            observer=observer,
            send_event=output.send,
            on_compaction=compacted,
        )


def _prepare(
    spec: HarnessLaunchSpec,
    executable: Path,
    clock: Clock,
    rng: random.Random,
    bind_model: ModelBinder,
    output: FrameOutput,
) -> _Resources:
    slices = build_slices(spec.settings)
    journal = CallJournal(call_journal_path(spec.meiva_home, spec.agent), spec.darwin)
    calls = _SessionCalls(journal, output)
    catalog = build_model_catalog(home=spec.meiva_home).recording(CallRecorder(calls.record, rng))
    llm = bind_model(spec, slices, catalog)
    if not spec.workspace.is_dir():
        raise ValueError(f"Meiva harness workspace is missing: {spec.workspace}")
    database = database_path(spec.meiva_home, spec.agent)
    for directory in reversed(database.parents[:4]):
        _ = ensure_private_dir(directory)
    MEIVA_HARNESS_DB.ensure(database, darwin=spec.darwin, timeout_s=_SQLITE_TIMEOUT_S)
    try:
        journal.ensure()
    except (OSError, SQLiteError, SchemaVersionError):
        # Calls still reach the Host as events; each one the journal cannot take is logged.
        logger.opt(exception=True).error("The call journal cannot be opened: {}", journal.database)
    return _Resources(spec, executable, clock, rng, llm, slices, catalog, calls)


async def _graph_result(runtime: HarnessRuntime) -> HarnessOutcome | Exception:
    try:
        return await runtime.run()
    except Exception as error:
        return error


async def _run_command(
    connection: _Connection, resources: _Resources, command: _Command, output: FrameOutput
) -> HarnessOutcome:
    resources.calls.command = command
    if command.turn_id is not None:
        await output.send(
            TurnStarted(command.turn_id, TurnOrigin.INPUT, (command.turn_id,), _GENERATION)
        )
    async with asyncio.TaskGroup() as tasks:
        graph = tasks.create_task(
            _graph_result(resources.runtime(connection, command, output)),
            name="meiva-harness-graph",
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
    connection: _Connection, prepare: Callable[[], _Resources], output: FrameOutput
) -> int:
    resources: _Resources | None = None
    while True:
        _ = await connection.wake.wait()
        connection.wake.clear()
        command = connection.active
        if connection.error.done():
            await output.send(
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
                resources = await asyncio.to_thread(prepare)
            except Exception as error:
                await output.send(
                    SessionFailed(
                        str(error) or _detail(error),
                        StreamEnd(StreamEndReason.CONFIGURATION_ERROR, _GENERATION),
                    )
                )
                return 1
        if command.turn_id is not None:
            await output.send(InputReceived(command.turn_id, AckSignal.STRONG, _GENERATION))
        try:
            result = await _run_command(connection, resources, command, output)
            command.settling = True
            await _send_outcome(connection, output, command, result, resources)
        except Exception as error:
            logger.opt(exception=True).error("Meiva Harness session failed")
            text = model_failure_text(error, model=resources.spec.model, catalog=resources.catalog)
            if command.turn_id is not None and text is not None:
                # The turn failed, not the session. The next session reads the credentials again.
                await output.send(TurnFaulted(command.turn_id, text))
                await output.send(SessionClosed("the model call failed"))
                return 0
            reason = (
                StreamEndReason.PROTOCOL_ERROR
                if connection.error.done()
                else StreamEndReason.PROCESS_ERROR
            )
            await output.send(SessionFailed(_detail(error), StreamEnd(reason, _GENERATION)))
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
    write_event: Callable[[ArpEvent], Awaitable[None]],
    bind_model: ModelBinder | None = None,
) -> int:
    """Serve a resident session over the given asynchronous frame streams."""
    frames = FrameOutput(write_event)

    def prepare() -> _Resources:
        binder = bind_model or bind_harness_model
        return _prepare(spec, executable, clock, rng, binder, frames)

    connection = _Connection(spec, clock, frames)
    connection.standing = await asyncio.to_thread(_resumed_standing_context, spec)
    connection.window_standing = connection.standing
    await frames.send(
        SessionStarted(
            spec.thread_id,
            spec.model,
            str(spec.workspace),
            resumed=database_path(spec.meiva_home, spec.agent).is_file(),
            standing_context=connection.standing is not None,
        )
    )
    async with asyncio.TaskGroup() as group:
        _ = group.create_task(frames.run(), name="meiva-harness-stdout")
        reader_task = group.create_task(_read_loop(reader, connection), name="meiva-harness-stdin")
        try:
            return await _serve_commands(connection, prepare, frames)
        finally:
            frames.finish()
            _ = reader_task.cancel()


def _resumed_standing_context(spec: HarnessLaunchSpec) -> str | None:
    """Recover the last Host snapshot from the resumed working window."""
    database = database_path(spec.meiva_home, spec.agent)
    try:
        messages = checkpoint_messages(database, spec.thread_id)
    except Exception as error:
        # The first turn reads the same checkpoint and reports what is wrong with it.
        logger.warning("Cannot read the last checkpoint: {}", _detail(error))
        return None
    for message in reversed(messages):
        if (
            isinstance(message, HumanMessage)
            and read_meiva_kwargs(message).get("meiva_note_tag") == NoteTag.CONTEXT
            and isinstance(message.content, str)
        ):
            note, _ = _standing_parts(message.content)
            if note is not None:
                return note
    return None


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


def _context(text: str, spec: HarnessLaunchSpec) -> ClaimedInbound:
    """What MMHR says in front of an input, or by itself: rendered text with no inbox row."""
    return ClaimedInbound(0, spec.agent, text, InboundKind.CONTEXT.value, "system:mmhr")


def _claimed(
    frame: MeivaPrompt, spec: HarnessLaunchSpec, timestamps: TimestampPolicy
) -> ClaimedInbound:
    followers = (_wrapped(item, timestamps) for item in frame.followers)
    text = "\n\n".join(filter(None, (frame.text, *followers)))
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


async def _send_outcome(
    connection: _Connection,
    output: FrameOutput,
    command: _Command,
    outcome: HarnessOutcome,
    resources: _Resources,
) -> None:
    first = command.first
    spec = resources.spec
    if isinstance(first, CompactFrame):
        await output.send(
            ContextUsage(
                outcome.used_tokens,
                resources.catalog.context_windows.get(spec.model),
                generation=_GENERATION,
            )
        )
        if outcome.detail is None:
            connection.window_standing = None
            await output.send(ContextCompacted(command_id=first.command_id))
        else:
            await output.send(CompactionFailed(first.command_id, outcome.detail))
        return

    def read_commit() -> CommittedTurn | None:
        with MEIVA_HARNESS_DB.read(
            database_path(spec.meiva_home, spec.agent), timeout_s=_SQLITE_TIMEOUT_S
        ) as conn:
            return read_committed_turn(conn, spec.thread_id, outcome.checkpoint_id)

    committed = await asyncio.to_thread(read_commit)
    turn_id = command.turn_id
    if turn_id is None or committed is None or committed.input_keys != outcome.input_keys:
        raise ValueError("Final checkpoint does not confirm the settled inputs")
    if committed.context is not None:
        await output.send(
            ContextUsage(
                committed.context.used_tokens,
                committed.context.window_tokens,
                turn_id,
                _GENERATION,
            )
        )
    for key in command.offered:
        if key not in committed.input_keys:
            await output.send(InputLost(key, _GENERATION))
    await output.send(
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
            write_event=partial(write_stream, stdout),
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
