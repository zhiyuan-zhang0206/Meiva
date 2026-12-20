"""Translate one resident Meiva Harness process stream into harness events."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from base.api_contracts.harness.jsonl import (
    AcceptedFrame,
    ClaimedFrame,
    CompactedFrame,
    CompactFrame,
    ContextReading,
    ErrorFrame,
    HarnessFrame,
    HostedContextFrame,
    InputFrame,
    InterruptFrame,
    LaunchableFrame,
    MessageBlockEndedFrame,
    MessageDeltaFrame,
    ReadyFrame,
    RejectedFrame,
    ResultFrame,
    StartedFrame,
    SteerFrame,
    ToolEndedFrame,
    ToolStartedFrame,
    dump_frame,
    parse_harness_frame,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec
from base.api_contracts.harness.values import OpenQuestion
from base.clock import Clock
from base.host.env.lifecycle import StopOutcome, stop_process
from base.host.env.process_lifecycle import ProcessKind, spawn_plan, stop_plan
from meiva_meta_harness.harness.cancel import CancelReport, unobserved_cancel
from meiva_meta_harness.harness.delivery import HarnessInput
from meiva_meta_harness.harness.events import (
    AckSignal,
    BridgeEvent,
    ContextCompacted,
    ContextUsage,
    InputInContext,
    InputLost,
    InputReceived,
    InputRejected,
    ReasoningDelta,
    SessionBound,
    SessionClosed,
    SessionFailed,
    SessionStarted,
    StreamEnd,
    StreamEndReason,
    TextBlockCompleted,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
    eof_reason,
)
from meiva_meta_harness.harness.session import (
    BackgroundWork,
    InputsNotWrittenError,
    ResumeIdentityMismatchError,
    SessionClosedError,
)

_FRAME_ERROR_DETAIL_CHARS = 2000
_PROCESS_KIND = ProcessKind.MEIVA_HARNESS


class RegisterHarnessProcess(Protocol):
    def __call__(
        self, agent: UUID, workspace: Path, pid: int, *, disabled: tuple[str, ...]
    ) -> AbstractContextManager[None]: ...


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
        label: Callable[[], str | None],
        questions: Callable[[], tuple[OpenQuestion, ...]],
        hosted_context: HostedContextFrame | None,
        register: RegisterHarnessProcess | None,
    ) -> None:
        self._spec = spec
        self._spec_path = spec_path
        self._clock = clock
        self.label = label
        self.questions = questions
        self._hosted_context = hosted_context
        self._executable = executable
        self._register = register
        self._registration = ExitStack()
        self._process: asyncio.subprocess.Process | None = None
        self._resumed = False
        self._reader = False
        self._closing: str | None = None
        self._write_lock = asyncio.Lock()
        self._prepared: dict[str, InputFrame] = {}
        self._offered: dict[str, int] = {}
        self._turn_id: str | None = None
        self._context: ContextUsage | None = None
        self._compact_id = 0
        self._compacting: asyncio.Future[str | None] | None = None

    @property
    def session_id(self) -> str:
        return str(self._spec.thread_id)

    async def start(self, *, resume: str | None = None) -> None:
        if self._process is not None or self._closing is not None:
            raise SessionClosedError("Meiva Harness session can only be started once")
        if resume is not None and resume != self.session_id:
            raise ResumeIdentityMismatchError(
                "Meiva Harness session does not match requested thread"
            )
        spec = self._spec
        self._process = await asyncio.create_subprocess_exec(
            str(self._executable),
            "-I",
            "-B",
            "-X",
            "utf8",
            "-m",
            "meiva_harness.cli",
            "--spec",
            str(self._spec_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            cwd=str(spec.workspace),
            env=dict(spec.environment),
            limit=16 * 1024 * 1024,
            start_new_session=spawn_plan(_PROCESS_KIND).start_new_session,
        )
        try:
            await self._await_ready(self._process)
            if self._register is not None:
                self._registration.enter_context(
                    self._register(
                        spec.agent, spec.workspace, self._process.pid, disabled=spec.sdk_disable
                    )
                )
        except BaseException:
            await self.close(reason="startup failed")
            raise

    async def _await_ready(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None  # noqa: S101
        raw = await process.stdout.readline()
        if not raw:
            raise SessionClosedError("Meiva Harness exited before becoming ready")
        frame = _frame(raw)
        if isinstance(frame, ErrorFrame):
            raise SessionClosedError(frame.detail)
        if not isinstance(frame, ReadyFrame):
            raise TypeError("Meiva Harness emitted an event before readiness")
        if frame.thread_id != self._spec.thread_id:
            raise ResumeIdentityMismatchError("Meiva Harness reported a different thread")
        self._resumed = frame.resumed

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

    async def events(self) -> AsyncGenerator[BridgeEvent, None]:
        process = self._process
        if process is None or self._reader:
            raise RuntimeError("Meiva Harness events require a started session and one reader")
        self._reader = True
        assert process.stdout is not None  # noqa: S101
        try:
            yield SessionStarted(self.session_id, self._spec.model, str(self._spec.workspace))
            yield SessionBound(self._spec.thread_id, self.session_id, self._resumed)
            while line := await process.stdout.readline():
                for event in self._translate(_frame(line)):
                    yield event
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

    def _translate(self, frame: HarnessFrame) -> Iterator[BridgeEvent]:
        match frame:
            case AcceptedFrame(input_keys=keys):
                for key in keys:
                    self._check_offered(key)
                    yield InputReceived(key, AckSignal.STRONG, self.generation)
            case StartedFrame(turn_id=turn_id, opening_key=opening_key):
                yield self._start_event(turn_id, opening_key)
            case ClaimedFrame(turn_id=turn_id, input_keys=keys):
                self._check_turn(turn_id)
                for key in keys:
                    self._check_offered(key)
                    yield InputInContext(key, turn_id, self.generation)
            case RejectedFrame(input_key=key, detail=detail):
                self._check_offered(key)
                del self._offered[key]
                yield InputRejected(key, detail, self.generation)
            case (
                MessageDeltaFrame()
                | MessageBlockEndedFrame()
                | ToolStartedFrame()
                | ToolEndedFrame()
            ):
                yield self._live_event(frame)
            case ResultFrame():
                yield from self._result_events(frame)
            case CompactedFrame():
                yield from self._compacted_events(frame)
            case ErrorFrame(phase="before_accept", detail=detail):
                yield SessionFailed(
                    detail, StreamEnd(StreamEndReason.CONFIGURATION_ERROR, self.generation)
                )
            case ErrorFrame(detail=detail):
                raise ValueError(detail)
            case ReadyFrame():
                raise ValueError("Meiva Harness emitted duplicate readiness")

    def _start_event(self, turn_id: str, opening_key: str | None) -> TurnStarted:
        if opening_key is not None:
            self._check_offered(opening_key)
        if self._turn_id is not None:
            raise ValueError("Meiva Harness started overlapping turns")
        self._turn_id = turn_id
        if opening_key is None:
            return TurnStarted(turn_id, TurnOrigin.HARNESS, (), self.generation)
        return TurnStarted(turn_id, TurnOrigin.INPUT, (opening_key,), self.generation)

    def _live_event(
        self,
        frame: MessageDeltaFrame | MessageBlockEndedFrame | ToolStartedFrame | ToolEndedFrame,
    ) -> BridgeEvent:
        turn_id = frame.turn_id
        self._check_turn(turn_id)
        match frame:
            case MessageDeltaFrame(kind="reply", block=block, text=text):
                return TextDelta(turn_id, text, block=block)
            case MessageDeltaFrame(block=block, text=text):
                return ReasoningDelta(turn_id, text, block=block)
            case MessageBlockEndedFrame(block=block, kind=kind):
                return TextBlockCompleted(turn_id, block, kind)
            case ToolStartedFrame(tool_call_id=tool_id, name=name, arguments=args):
                return ToolUse(turn_id, tool_id, name, dict(args))
            case ToolEndedFrame(tool_call_id=tool_id, failed=failed, text=text):
                return ToolResult(turn_id, tool_id, failed, text)

    def _result_events(self, frame: ResultFrame) -> Iterator[BridgeEvent]:
        self._check_turn(frame.turn_id)
        committed = frame.committed
        if committed.ref.session_id != self.session_id:
            raise ValueError("Meiva Harness result names a different session")
        for item in committed.inputs:
            self._check_offered(item.input_key)
            if self._offered[item.input_key] != item.inbox_id:
                raise ValueError("Meiva Harness result names a different inbox input")
            del self._offered[item.input_key]
        for key in frame.lost_keys:
            self._check_offered(key)
            del self._offered[key]
        self._turn_id = None
        if committed.context is not None:
            yield self._reading(committed.context, turn_id=frame.turn_id)
        for key in frame.lost_keys:
            yield InputLost(key, self.generation)
        yield TurnCompleted(
            turn_id=frame.turn_id,
            session_id=self.session_id,
            text=committed.reply or "",
            subtype=committed.status,
            is_error=committed.status == "failed",
            interrupted=committed.status == "interrupted",
            stop_reason=frame.detail,
            num_turns=1,
            duration_ms=0,
            usage=Usage(),
            cost_usd=None,
            cumulative_cost_usd=None,
            permission_denials=(),
            generation=self.generation,
            committed=committed,
        )

    def _compacted_events(self, frame: CompactedFrame) -> Iterator[BridgeEvent]:
        pending = self._compacting
        if pending is None or pending.done() or frame.command_id != self._compact_id:
            raise ValueError("Meiva Harness replied to an unknown compact command")
        pending.set_result(frame.error)
        if frame.error is None:
            yield ContextCompacted()
        if frame.context is not None:
            yield self._reading(frame.context)

    def _reading(self, reading: ContextReading, *, turn_id: str | None = None) -> ContextUsage:
        self._context = ContextUsage(
            reading.used_tokens, reading.window_tokens, turn_id, self.generation
        )
        return self._context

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

    def prepare(self, frame: InputFrame) -> None:
        self._prepared[frame.input_key] = frame

    def _prepared_input(self, entry: HarnessInput) -> InputFrame:
        frame = self._prepared.pop(entry.key, None)
        if frame is None or entry.key in self._offered:
            raise ValueError(f"Meiva Harness input {entry.key!r} is not prepared for delivery")
        return frame

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        if len(inputs) != 1:
            raise ValueError("Meiva Harness needs one combined input per delivery")
        async with self._write_lock:
            frame = self._prepared_input(inputs[0])
            await self._send_input(frame, frame)

    async def steer(self, entry: HarnessInput, turn_id: str, generation: int) -> bool:
        async with self._write_lock:
            frame = self._prepared_input(entry)
            if self.generation != generation or self._turn_id != turn_id:
                return False
            await self._send_input(frame, SteerFrame(version=2, turn_id=turn_id, input=frame))
        return True

    async def _send_input(self, frame: InputFrame, message: InputFrame | SteerFrame) -> None:
        writer = self._writer(frozenset({frame.input_key}))
        self._offered[frame.input_key] = frame.inbox_id
        self._hosted_context = frame.hosted_context
        writer.write(dump_frame(message))
        await writer.drain()

    def _writer(self, keys: frozenset[str] = frozenset()) -> asyncio.StreamWriter:
        process = self._process
        if self._closing is not None or process is None or process.returncode is not None:
            raise InputsNotWrittenError("Meiva Harness session is closed", keys)
        assert process.stdin is not None  # noqa: S101
        return process.stdin

    async def _send_control(self, frame: LaunchableFrame) -> None:
        writer = self._writer()
        writer.write(dump_frame(frame))
        await writer.drain()

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        process = self._process
        selected = self._turn_id if turn_id is None else turn_id
        if selected is not None and selected == self._turn_id:
            # The child checks the target again at the actual dispatch boundary.
            await self._send_control(InterruptFrame(version=2, turn_id=selected))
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
                version=2,
                command_id=self._compact_id,
                claimed_at=self._clock.now(),
                label=self.label(),
                open_questions=self.questions(),
                hosted_context=self._hosted_context,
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


def _frame(raw: bytes) -> HarnessFrame:
    try:
        return parse_harness_frame(raw)
    except ValidationError as error:
        detail = str(error)[:_FRAME_ERROR_DETAIL_CHARS]
        raise ValueError(f"Meiva Harness emitted an invalid frame: {detail}") from error
