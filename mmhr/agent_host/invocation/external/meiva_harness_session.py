"""Own the resident Meiva Harness process and its ARP connection."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from base.api_contracts.harness.arp.commands import HarnessInput, SteerCommand
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    CompactionFailed,
    ContextCompacted,
    ContextUsage,
    InputInContext,
    InputLost,
    InputReceived,
    InputRejected,
    ReasoningDelta,
    SessionClosed,
    SessionFailed,
    SessionStarted,
    StreamEnd,
    StreamEndReason,
    TextBlockCompleted,
    TextDelta,
    TimelineItemAdded,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
    eof_reason,
)
from base.api_contracts.harness.arp.jsonl import (
    MAX_HARNESS_FRAME_BYTES,
    ArpCommand,
    CompactFrame,
    InterruptFrame,
    dump_command,
    parse_event,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec
from base.api_contracts.harness.values import OpenQuestion
from base.clock import Clock
from base.host.env.lifecycle import StopOutcome, apply_spawn_nice, stop_process
from base.host.env.process_lifecycle import ProcessKind, spawn_plan, stop_plan
from base.lm.harness.cancel import CancelReport, unobserved_cancel
from base.lm.harness.session import (
    BackgroundWork,
    InputsNotWrittenError,
    ResumeIdentityMismatchError,
    SessionClosedError,
)

_FRAME_ERROR_DETAIL_CHARS = 2000
_PROCESS_KIND = ProcessKind.MEIVA_HARNESS


class RegisterHarnessProcess(Protocol):
    def __call__(self, agent: UUID, pid: int) -> AbstractContextManager[None]: ...


class MeivaHarnessSession:
    harness = "meiva"
    generation = 1

    def __init__(
        self,
        spec: HarnessLaunchSpec,
        spec_path: Path,
        *,
        executable: Path,
        clock: Clock,
        questions: Callable[[], tuple[OpenQuestion, ...]],
        register: RegisterHarnessProcess | None,
    ) -> None:
        self._spec = spec
        self._spec_path = spec_path
        self._clock = clock
        self.questions = questions
        self._executable = executable
        self._register = register
        self._registration = ExitStack()
        self._process: asyncio.subprocess.Process | None = None
        self._started: SessionStarted | None = None
        self._reader = False
        self._closing: str | None = None
        self._write_lock = asyncio.Lock()
        # The inbox row of each offered input; a note MMHR adds by itself has none.
        self._offered: dict[str, int | None] = {}
        self._turn_id: str | None = None
        self._context: ContextUsage | None = None
        self._compact_id = 0
        self._compacting: asyncio.Future[str | None] | None = None

    @property
    def session_id(self) -> str:
        return str(self._spec.thread_id)

    @property
    def has_standing_context(self) -> bool:
        """Whether the window the session resumed still holds MMHR's standing context."""
        return self._started is not None and self._started.standing_context is True

    async def start(self, *, resume: str | None = None) -> None:
        if self._process is not None or self._closing is not None:
            raise SessionClosedError("Meiva Harness session can only be started once")
        if resume is not None and resume != self.session_id:
            raise ResumeIdentityMismatchError(
                "Meiva Harness session does not match requested thread"
            )
        spec = self._spec
        plan = spawn_plan(_PROCESS_KIND)
        self._process = await asyncio.create_subprocess_exec(
            str(self._executable.resolve(strict=True)),
            "session",
            "--spec",
            str(self._spec_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            cwd=str(spec.workspace),
            env=dict(spec.environment),
            limit=MAX_HARNESS_FRAME_BYTES,
            start_new_session=plan.start_new_session,
        )
        _ = apply_spawn_nice(self._process.pid, plan)
        try:
            await self._await_ready(self._process)
            if self._register is not None:
                self._registration.enter_context(self._register(spec.agent, self._process.pid))
        except BaseException:
            await self.close(reason="startup failed")
            raise

    async def _await_ready(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None  # noqa: S101
        raw = await process.stdout.readline()
        if not raw:
            raise SessionClosedError("Meiva Harness exited before becoming ready")
        event = _event(raw)
        if isinstance(event, SessionFailed):
            raise SessionClosedError(event.error)
        if not isinstance(event, SessionStarted):
            raise TypeError("Meiva Harness emitted an event before readiness")
        if event.session_id != self.session_id:
            raise ResumeIdentityMismatchError("Meiva Harness reported a different thread")
        self._started = event

    @property
    def cli_pid(self) -> int | None:
        return None if self._process is None else self._process.pid

    @property
    def exit_code(self) -> int | None:
        return None if self._process is None else self._process.returncode

    async def close(self, *, reason: str = "closed") -> None:
        if self._closing is not None:
            return
        self._closing = reason
        process = self._process
        if process is None or process.returncode is not None:
            self._registration.close()
            return
        assert process.stdin is not None  # noqa: S101
        writer = process.stdin
        loop = asyncio.get_running_loop()

        def request_eof() -> None:
            _ = loop.call_soon_threadsafe(writer.close)

        try:
            plan = stop_plan(_PROCESS_KIND)
            outcome = await asyncio.to_thread(
                stop_process,
                process.pid,
                plan=plan,
                request=request_eof,
            )
            if outcome.outcome is StopOutcome.SURVIVED:
                raise RuntimeError(f"Meiva Harness tree survived stop: {outcome.survivors}")
            _ = await asyncio.wait_for(process.wait(), timeout=plan.kill_wait_s)
        finally:
            self._registration.close()

    async def events(self) -> AsyncGenerator[ArpEvent, None]:
        process = self._process
        if process is None or self._started is None or self._reader:
            raise RuntimeError("Meiva Harness events require a started session and one reader")
        self._reader = True
        assert process.stdout is not None  # noqa: S101
        try:
            yield self._started
            while line := await process.stdout.readline():
                event = _event(line)
                self._observe(event)
                yield event
                if isinstance(event, (SessionClosed, SessionFailed)):
                    return
            code = await process.wait()
            if self._closing is not None and code == 0:
                yield SessionClosed(self._closing)
            else:
                yield SessionFailed(
                    f"Meiva Harness session exited with status {code}",
                    StreamEnd(eof_reason(code), self.generation, code),
                )
        except (OSError, ValueError) as error:
            yield SessionFailed(
                str(error), StreamEnd(StreamEndReason.PROTOCOL_ERROR, self.generation)
            )
        finally:
            self._fail_compact("Meiva Harness session ended during compaction")

    def _observe(self, event: ArpEvent) -> None:
        match event:
            case InputReceived() | InputInContext() | InputRejected() | InputLost():
                self._observe_input(event)
            case TurnStarted(turn_id=turn_id, keys=keys):
                if self._turn_id is not None:
                    raise ValueError("Meiva Harness started overlapping turns")
                for key in keys:
                    self._check_offered(key)
                self._turn_id = turn_id
            case TextDelta() | ReasoningDelta() | TextBlockCompleted() | TimelineItemAdded():
                self._check_turn(event.turn_id)
            case TurnCompleted() | TurnFaulted():
                self._end_turn(event)
            case ContextUsage(turn_id=turn_id):
                if turn_id is not None:
                    self._check_turn(turn_id)
                self._context = event
            case ContextCompacted(command_id=command_id) if command_id is not None:
                self._complete_compact(command_id, None)
            case ContextCompacted(turn_id=turn_id) if turn_id is not None:
                self._check_turn(turn_id)
            case CompactionFailed(command_id=command_id, error=error):
                self._complete_compact(command_id, error)
            case SessionStarted():
                raise ValueError("Meiva Harness emitted duplicate readiness")
            case _:
                pass

    def _observe_input(
        self, event: InputReceived | InputInContext | InputRejected | InputLost
    ) -> None:
        key = event.key
        if isinstance(event, InputInContext):
            self._check_turn(event.turn_id)
        self._check_offered(key)
        read_note = isinstance(event, InputInContext) and self._offered[key] is None
        if read_note or isinstance(event, InputRejected | InputLost):
            del self._offered[key]

    def _end_turn(self, event: TurnCompleted | TurnFaulted) -> None:
        self._check_turn(event.turn_id)
        if isinstance(event, TurnCompleted):
            self._settle_committed(event)
        self._turn_id = None

    def _settle_committed(self, event: TurnCompleted) -> None:
        committed = event.committed
        if committed is None or committed.ref.session_id != self.session_id:
            raise ValueError("Meiva Harness result lacks committed evidence for its session")
        for item in committed.inputs:
            self._check_offered(item.input_key)
            if self._offered[item.input_key] != item.inbox_id:
                raise ValueError("Meiva Harness result names a different inbox input")
        for key in committed.input_keys:
            del self._offered[key]

    def _complete_compact(self, command_id: int, error: str | None) -> None:
        pending = self._compacting
        if pending is None or pending.done() or command_id != self._compact_id:
            raise ValueError("Meiva Harness replied to an unknown compact command")
        pending.set_result(error)

    def _fail_compact(self, detail: str) -> None:
        pending = self._compacting
        if pending is not None and not pending.done():
            pending.set_result(detail)

    def _check_offered(self, key: str) -> None:
        if key not in self._offered:
            raise ValueError(f"Meiva Harness event names an unoffered input {key!r}")

    def _check_turn(self, turn_id: str) -> None:
        if self._turn_id != turn_id:
            raise ValueError(f"Meiva Harness event names a different turn {turn_id!r}")

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        if len(inputs) != 1:
            raise ValueError("Meiva Harness needs one combined input per delivery")
        async with self._write_lock:
            await self._send_input(inputs[0])

    async def steer(self, command: SteerCommand) -> bool:
        async with self._write_lock:
            if (self._turn_id, self.generation) != (command.turn_id, command.generation):
                return False
            await self._send_input(command)
        return True

    async def refresh_standing(self, command: SteerCommand) -> bool:
        """Offer a newer snapshot from the event reader, without waiting on stdin drain."""
        if (self._turn_id, self.generation) != (command.turn_id, command.generation):
            return False
        try:
            writer = self._writer()
        except InputsNotWrittenError:
            return False
        # Allow one refresh in the transport buffer. When it is still draining, the
        # context window leaves the revision due so the next offer carries it.
        if writer.transport.get_write_buffer_size():
            return False
        self._write_input(command, writer)
        return True

    async def _send_input(self, command: HarnessInput | SteerCommand) -> None:
        key = command.input.key if isinstance(command, SteerCommand) else command.key
        writer = self._writer(frozenset({key}))
        self._write_input(command, writer)
        await writer.drain()

    def _write_input(
        self, command: HarnessInput | SteerCommand, writer: asyncio.StreamWriter
    ) -> None:
        entry = command.input if isinstance(command, SteerCommand) else command
        prompt = entry.prompt
        joins = isinstance(command, SteerCommand)
        if (prompt is None and not joins) or entry.key in self._offered:
            raise ValueError(f"Meiva Harness input {entry.key!r} is not ready for delivery")
        line = dump_command(command)
        self._offered[entry.key] = None if prompt is None else prompt.inbox_id
        writer.write(line)

    def _writer(self, keys: frozenset[str] = frozenset()) -> asyncio.StreamWriter:
        process = self._process
        if self._closing is not None or process is None or process.returncode is not None:
            raise InputsNotWrittenError("Meiva Harness session is closed", keys)
        assert process.stdin is not None  # noqa: S101
        return process.stdin

    async def _send_control(self, command: ArpCommand) -> None:
        writer = self._writer()
        writer.write(dump_command(command))
        await writer.drain()

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        process = self._process
        selected = self._turn_id if turn_id is None else turn_id
        if selected is not None and selected == self._turn_id:
            # The child checks the target again at the actual dispatch boundary.
            await self._send_control(InterruptFrame(turn_id=selected))
        return unobserved_cancel(
            turn_id=selected,
            cli_pid=None if process is None else process.pid,
            cli_alive=None if process is None else process.returncode is None,
        )

    async def compact(self) -> None:
        async with self._write_lock:
            if self._turn_id is not None or self._offered or self._compacting is not None:
                raise RuntimeError("Meiva Harness compaction requires an idle session")
            self._compact_id += 1
            pending: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
            self._compacting = pending
            frame = CompactFrame(
                command_id=self._compact_id,
                claimed_at=self._clock.now(),
                open_questions=await asyncio.to_thread(self.questions),
            )
            try:
                await self._send_control(frame)
                error = await asyncio.shield(pending)
            finally:
                self._compacting = None
        if error is not None:
            raise RuntimeError(error)

    def context_usage(self) -> ContextUsage | None:
        return self._context

    def background_work(self) -> BackgroundWork:
        return BackgroundWork()


def _event(raw: bytes) -> ArpEvent:
    try:
        return parse_event(raw)
    except ValidationError as error:
        detail = str(error)[:_FRAME_ERROR_DETAIL_CHARS]
        raise ValueError(f"Meiva Harness emitted an invalid frame: {detail}") from error
