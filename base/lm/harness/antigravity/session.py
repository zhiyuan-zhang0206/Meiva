from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path

import httpx

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    AckSignal,
    ArpEvent,
    AssistantText,
    InputRejected,
    SessionFailed,
    SessionStarted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.reconciliation.opening import (
    AgyOpening,
    SessionCleanup,
)
from base.lm.harness.antigravity.session_ops import (
    CompactionWatcher,
    SessionOperations,
)
from base.lm.harness.antigravity.trajectory import (
    RunStatus,
    Trajectory,
    live_step_status,
)
from base.lm.harness.antigravity.transcript.input_store import (
    drop_input,
    log_prompt,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    IncrementalTranscriptReader,
    TranscriptSnapshot,
    agy_home,
)
from base.lm.harness.antigravity.transport import (
    AgyTransport,
    TransportClosedError,
)
from base.lm.harness.antigravity.turns.foreground import PromptTurn, unwritten
from base.lm.harness.antigravity.wire.acp import ToolCall
from base.lm.harness.base_session import (
    EVENT_STREAM_END,
    ActiveTurn,
    SessionBinding,
    SessionClock,
)
from base.lm.harness.cancel import CancelReport, spawned_since, unobserved_cancel
from base.lm.harness.delivery import (
    HarnessInput,
    InputPreparation,
    validated_batch,
)
from base.lm.harness.process import ChildProbe
from base.lm.harness.session import (
    BackgroundWork,
    InputsNotWrittenError,
    SessionClosedError,
    SessionTotals,
)
from base.log import logger

TRANSCRIPT_POLL_SECONDS = 0.5


def _trajectory_allows_schedule_detach(
    trajectory: Trajectory,
    *,
    expected_last_step: int,
) -> bool:
    if trajectory.status is not RunStatus.IDLE:
        return False
    steps = trajectory.steps
    if not steps or trajectory.num_steps != len(steps):
        return False
    live = [step for step in steps if live_step_status(step.status)]
    if not live:
        return False
    if not all(step.armed_timer for step in live):
        return False
    last = steps[-1]
    return (
        last.index == expected_last_step
        and last.kind == "CORTEX_STEP_TYPE_PLANNER_RESPONSE"
        and last.status == "CORTEX_STEP_STATUS_DONE"
    )


class AgySession(SessionOperations):
    harness = "antigravity"

    def __init__(
        self,
        config: AntigravityConfig,
        *,
        environ: Mapping[str, str] | None = None,
        binding: SessionBinding,
        probe: ChildProbe | None = None,
        transport_factory: Callable[[], AgyTransport],
        clock: SessionClock,
        home: Path | None = None,
        on_process: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(
            config, binding=binding, probe=probe, totals=SessionTotals(cost_usd=None), clock=clock
        )
        self._on_process = on_process
        self._environ = dict(environ) if environ else None
        has_home = home is not None or bool(environ and environ.get("HOME"))
        self._home = agy_home(home, environ) if has_home else None
        self._opening = AgyOpening(transport_factory)
        self._closing = SessionCleanup()
        self._transport: AgyTransport | None = None
        self._transport_failed = False
        self._ended = False
        self._retirement: asyncio.Task[None] | None = None
        self._detach_task: asyncio.Task[None] | None = None
        self._detach_warned_turn: str | None = None
        # The transport whose processes may still run, until a close of it succeeds.
        self._unclosed: AgyTransport | None = None
        self._prompt_turn: PromptTurn | None = None
        self._tools: dict[str, ToolCall] = {}
        self._transcript_reader = IncrementalTranscriptReader()
        self._record_revision: tuple[int, ...] | None = None
        self._work_snapshot = BackgroundWork(unverified=True)
        self._work_task: asyncio.Task[None] | None = None
        self._next_work_check = 0.0
        self._compactions = CompactionWatcher()
        self._compact = None

    def _emit(self, event: ArpEvent) -> None:
        if isinstance(event, AssistantText):
            event = replace(event, generation=self.generation)
        super()._emit(event)
        if isinstance(event, InputRejected):
            drop_input(self._home, self._session_id, event)

    async def start(self, *, resume: str | None = None, fork_from: str | None = None) -> None:
        if self._session_id is not None or self._opening.active:
            raise RuntimeError("session already started")
        if self._closed:
            raise SessionClosedError("session is closed")
        if resume is not None and fork_from is not None:
            raise ValueError("cannot set both resume and fork_from")
        resolved_resume = None if fork_from is not None else await self._resolve_resume(resume)
        await self._enter_tasks()
        try:
            _ = await self._open_transport(resolved_resume, fork_from=fork_from)
        except BaseException:
            if not self._closed:
                await self._close_tasks()
            raise

    async def _open_transport(
        self, resume: str | None, *, fork_from: str | None = None
    ) -> AgyTransport:
        if self._closed:
            raise SessionClosedError("session is closed")
        generation = self._begin_generation()
        return await self._opening.run(
            resume,
            agent_id=self.agent_id,
            current=lambda: not self._closed and generation == self.generation,
            install=partial(self._install_transport, generation),
            retire=partial(self._close_transport, broken=True),
            fork_from=fork_from,
        )

    async def _install_transport(
        self,
        generation: int,
        transport: AgyTransport,
        session_id: str,
    ) -> None:
        if self._on_process is not None:
            if transport.pid is None:
                raise RuntimeError("Antigravity did not start an ACP process")
            await self._on_process(transport.pid)
        previous_session = self._session_id
        self._transport_failed, self._retirement, self._session_id = False, None, session_id
        if previous_session != session_id:
            self._compactions.reset()
            transcript = await asyncio.to_thread(self.transcript)
            self._record_revision = transcript.revision
            self._observe_compaction(transcript, emit=False)
        self._model = self.config.model
        self._emit(SessionStarted(session_id, self.config.model, str(self.config.cwd)))
        await self._bind()
        self._transport = transport
        for frame in transport.acp.buffered_events():
            self._handle(transport, frame)
        self._reader = self._spawn(self._read_loop(transport, generation))
        self._maybe_refresh_work(transport)
        _ = self._spawn(self._watch(transport, generation))

    async def close(self, *, reason: str = "closed") -> None:
        self._closed = True
        await self._closing.run(partial(self._close, reason))

    async def _close(self, reason: str) -> None:
        self._invalidate_work()
        self._transcript_reader.reset()
        if self._prompt_turn is not None:
            self._prompt_turn.finished.set()
        if (ticket := self._active) is not None:
            if ticket.started_at is None:
                self._apply(self._ledger.rejected(ticket.input_key, reason))
            ticket.interrupt_ready.set()
        self._fail_compact("Antigravity session closed during compaction")
        transport = self._transport
        self._active = self._prompt_turn = self._transport = None
        try:
            await self._opening.close()
            if transport is not None:
                await self._close_transport(transport)
            await self._await_retirement()
        finally:
            await self._close_tasks()
            if not self._ended:
                self._ended = True
                self._finish_close(reason)

    async def _close_transport(self, transport: AgyTransport, *, broken: bool = False) -> None:
        self._unclosed = transport
        try:
            await transport.close(broken=broken)
            self._unclosed = None
        finally:
            self._exit_code, self._close_isolated = transport.returncode, transport.close_isolated

    @property
    def cli_pid(self) -> int | None:
        return self._transport.pid if self._transport is not None else None

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        await self.deliver_with_opening(inputs)

    async def steer(self, command: SteerCommand) -> bool:
        turn, transport = self._prompt_turn, self._live_transport()
        if (
            turn is None
            or transport is None
            or self.generation != command.generation
            or turn.ticket.turn_id != command.turn_id
            or turn.ticket.interrupt_requested
        ):
            return False
        try:
            blocks = transport.prompt_input(command.input)
        except ValueError:
            return False
        self._ledger = self._ledger.sent(command.input.key)
        try:
            self._send_prompt(transport, turn, command.input, blocks)
        except (TransportClosedError, OSError) as exc:
            self._retire_transport(transport, exc)
        else:
            await self._flush_prompt(transport)
        return True

    async def deliver_with_opening(
        self, inputs: Sequence[HarnessInput], prepare: InputPreparation | None = None
    ) -> None:
        batch = validated_batch(inputs)
        for entry in batch:
            self._ledger = self._ledger.sent(entry.key)
        try:
            await self._deliver_batch(batch, prepare)
        except SessionClosedError as exc:
            unsent = frozenset(entry.key for entry in batch if unwritten(self._ledger, entry.key))
            if not unsent:
                raise
            for key in unsent:
                self._apply(self._ledger.rejected(key, str(exc)))
            raise InputsNotWrittenError(str(exc), unsent) from exc

    async def _deliver_batch(
        self, batch: Sequence[HarnessInput], prepare: InputPreparation | None
    ) -> None:
        for index, entry in enumerate(batch):
            transport = await self._dispatch(entry, prepare)
            if transport is not None:
                await self._flush_prompt(transport)
            if self._closed:
                raise SessionClosedError("session is closed")
            if self._transport_failed and (
                index + 1 < len(batch) or unwritten(self._ledger, entry.key)
            ):
                raise SessionClosedError("agy ACP delivery stopped")

    async def _dispatch(
        self, entry: HarnessInput, prepare: InputPreparation | None
    ) -> AgyTransport | None:
        if self._closed:
            raise SessionClosedError("session is closed")
        ticket = self._active
        if ticket is None:
            ticket = self._start_input_turn(entry, prepare=prepare)
            _ = await ticket.interrupt_ready.wait()
            return self._transport if ticket.started_at is not None else None
        turn, transport = self._prompt_turn, self._transport
        if turn is None or transport is None or ticket.interrupt_requested:
            self._apply(self._ledger.rejected(entry.key, "agy is not accepting input"))
            return None
        try:
            prepared = prepare(entry) if prepare is not None else entry
            self._send_prompt(transport, turn, prepared, transport.prompt_input(prepared))
        except ValueError as exc:
            self._apply(self._ledger.rejected(entry.key, str(exc)))
            return None
        except (TransportClosedError, OSError) as exc:
            self._retire_transport(transport, exc)
        return transport

    async def _flush_prompt(self, transport: AgyTransport) -> None:
        if self._transport is not transport or self._closed:
            return
        try:
            await transport.flush_prompt()
        except (TimeoutError, TransportClosedError, OSError) as exc:
            self._retire_transport(
                transport, RuntimeError(f"agy ACP prompt write failed: {exc or type(exc).__name__}")
            )

    async def _begin(self, ticket: ActiveTurn) -> None:
        transport = None
        try:
            transport = await self._prepare_prompt_transport()
            pid = transport.pid
            self._baseline = self._probe.tool_processes(pid) if pid is not None else {}
            transcript = await asyncio.to_thread(self.transcript)
            # An input the CLI cannot take fails here, before the turn holds anything of it.
            entry = ticket.prepare_input()
            blocks = transport.prompt_input(entry)
            turn = PromptTurn(ticket, len(transcript.rows))
            self._prompt_turn = turn
            ticket.started_at = self._monotonic()
            self._send_prompt(transport, turn, entry, blocks, starts_turn=True)
        except Exception as exc:
            if self._active is ticket:
                if transport is not None and self._prompt_turn is not None:
                    self._retire_transport(transport, exc)
                else:
                    msg = f"agy ACP turn could not start: {exc}"
                    self._apply(self._ledger.rejected(ticket.input_key, msg))
                    self._fail_turn(ticket, exc)
        finally:
            ticket.interrupt_ready.set()

    async def _prepare_prompt_transport(self) -> AgyTransport:
        if self._transport is not None:
            return self._transport
        await self._await_retirement()
        return await self._open_transport(self._session_id)

    def _send_prompt(
        self,
        transport: AgyTransport,
        turn: PromptTurn,
        entry: HarnessInput,
        blocks: list[dict[str, object]],
        *,
        starts_turn: bool = False,
    ) -> None:
        request = transport.acp.next_request_id()
        turn.register_request(request, entry.key)

        def writing() -> None:
            log_prompt(self._home, self._session_id, entry.key, blocks)
            self._ledger = self._ledger.scoped(entry.key, turn.ticket.turn_id)

        transport.acp.prompt(request, blocks, before_write=writing)
        if starts_turn:
            self._emit(
                TurnStarted(turn.ticket.turn_id, TurnOrigin.INPUT, (entry.key,), self.generation)
            )
        self._apply(self._ledger.received(entry.key, AckSignal.WEAK))

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        ticket = await self._interrupt_target(turn_id)
        transport, turn = self._transport, self._prompt_turn
        pid = transport.pid if transport is not None else None
        if ticket is None or turn is None or transport is None or pid is None:
            cli_alive = transport.alive if transport else None
            return unobserved_cancel(turn_id=turn_id, cli_pid=pid, cli_alive=cli_alive)
        observed = self._probe.tool_processes(pid)
        spawned = spawned_since(observed, self._baseline)
        started = self._monotonic()
        try:
            self._invalidate_work()
            transport.cancel()
            async with asyncio.timeout(self.config.cancel_settle_seconds):
                _ = await turn.finished.wait()
        except (TimeoutError, OSError, TransportClosedError) as exc:
            self._retire_transport(
                transport, RuntimeError(f"agy ACP cancel unconfirmed: {exc or type(exc).__name__}")
            )
        interrupt_ms = (self._monotonic() - started) * 1000
        if not turn.interrupted:
            await self._await_retirement()
            return unobserved_cancel(
                turn_id=ticket.turn_id,
                cli_pid=pid,
                cli_alive=transport.alive,
                interrupt_ms=interrupt_ms,
            )
        if self._transport is transport:
            self._maybe_refresh_work(transport)
        return await transport.report_cancel(
            self._probe,
            observed,
            spawned,
            turn_id=ticket.turn_id,
            interrupt_ms=interrupt_ms,
            pid=pid,
        )

    async def _read_loop(self, transport: AgyTransport, generation: int) -> None:
        try:
            async for payload in transport.events():
                if self._transport is transport and self._ledger.accepts(generation):
                    self._handle(transport, payload)
            error: BaseException = await transport.stream_end()
        except Exception as exc:
            error = exc
        self._retire_transport(transport, error)

    def _retire_transport(self, transport: AgyTransport, error: BaseException) -> None:
        if self._transport is not transport or self._closed:
            return
        failure = transport.stream_error(error)
        self._fail_compact(
            f"agy ACP transport exited during compaction: {failure or 'stream ended'}"
        )
        self._transport = None
        self._transport_failed = True
        self.on_change()
        self._invalidate_work()
        self._tools.clear()
        self._transcript_reader.reset()
        self._retirement = self._spawn(self._close_retired(transport))
        self._emit(transport.stream_failure(failure, generation=self.generation))
        self._fail_prompt_turn(failure)

    async def _close_retired(self, transport: AgyTransport) -> None:
        try:
            await self._close_transport(transport, broken=True)
        except (RuntimeError, OSError, TimeoutError) as exc:
            self._emit(SessionFailed(error=str(exc)))

    async def _await_retirement(self) -> None:
        """Return once no process of an earlier transport is left; close it again if that failed."""
        if self._retirement is not None:
            _ = await asyncio.wait((self._retirement,))
        if self._unclosed is not None:
            await self._close_transport(self._unclosed, broken=True)

    def transcript(self) -> TranscriptSnapshot:
        return self._transcript_reader.for_session(self._session_id, home=self._home)

    async def _watch(self, transport: AgyTransport, generation: int) -> None:
        while self._transport is transport and self._ledger.accepts(generation):
            await self._clock.asleep(TRANSCRIPT_POLL_SECONDS)
            if self._transport is not transport or not await transport.acp.watch_stdout():
                return
            transport.observe_children()
            try:
                transcript = await asyncio.to_thread(self.transcript)
                if self._transport is not transport or not self._ledger.accepts(generation):
                    return
                self._observe_record(transcript)
            except (OSError, ValueError) as exc:
                if self._transport is transport and self._ledger.accepts(generation):
                    self._fail_prompt_turn(exc)
            else:
                self._maybe_detach_schedule_turn(transport, transcript)
            self._maybe_refresh_work(transport)

    def _schedule_detach_candidate(
        self, turn: PromptTurn, transcript: TranscriptSnapshot
    ) -> int | None:
        if turn.stop_pending or turn.ticket.interrupt_requested or not turn.requests:
            return None
        rows = transcript.rows
        if not rows or turn.unanswered_from(transcript) is not None:
            return None
        final = rows[-1]
        last = final.get("step_index")
        if type(last) is not int or (
            final.get("type"),
            final.get("status"),
            bool(final.get("tool_calls")),
        ) != ("PLANNER_RESPONSE", "DONE", False):
            return None
        return last

    def _maybe_detach_schedule_turn(
        self, transport: AgyTransport, transcript: TranscriptSnapshot
    ) -> None:
        turn = self._prompt_turn
        if turn is None or (self._detach_task is not None and not self._detach_task.done()):
            return
        last = self._schedule_detach_candidate(turn, transcript)
        if last is not None:
            self._detach_task = self._spawn(
                self._check_schedule_detach(transport, turn, turn.latest, last)
            )

    async def _check_schedule_detach(
        self, transport: AgyTransport, turn: PromptTurn, request: int, expected_last_step: int
    ) -> None:
        # agy keeps the request open for a pending timer even after settling the reply.
        # Connect must account for every live step before releasing the foreground slot.
        try:
            trajectory = await transport.trajectory()
        except (OSError, RuntimeError, ValueError) as exc:
            if self._detach_warned_turn != turn.ticket.turn_id:
                self._detach_warned_turn = turn.ticket.turn_id
                logger.warning(
                    "Could not verify agy trajectory before detaching schedule timer: {}", exc
                )
            return
        if not _trajectory_allows_schedule_detach(
            trajectory, expected_last_step=expected_last_step
        ):
            return
        transcript = await self._turn_record(turn, request)
        if (
            transcript is not None
            and self._transport is transport
            and self._schedule_detach_candidate(turn, transcript) == expected_last_step
        ):
            self._finish_turn(turn, "end_turn", transcript)

    def _invalidate_work(self) -> None:
        if self._work_task is not None:
            _ = self._work_task.cancel()
        self._work_snapshot = BackgroundWork(unverified=True)
        self._work_task = None
        self._next_work_check = 0.0

    def _maybe_refresh_work(self, transport: AgyTransport) -> None:
        if self._work_task is not None and not self._work_task.done():
            return
        now = self._monotonic()
        if now < self._next_work_check:
            return
        self._next_work_check = now + self.config.background_rpc_refresh_seconds
        self._work_task = self._spawn(self._refresh_work(transport))

    async def _refresh_work(self, transport: AgyTransport) -> None:
        try:
            snapshot = await transport.background_work()
        except (OSError, RuntimeError, ValueError, httpx.HTTPError):
            snapshot = BackgroundWork(unverified=True)
        if self._transport is transport and snapshot != self._work_snapshot:
            self._work_snapshot = snapshot
            self.on_change()

    def background_work(self) -> BackgroundWork:
        if self._closed or self._transport is None:
            return BackgroundWork()
        return self._work_snapshot

    def _live_transport(self) -> AgyTransport | None:
        transport = self._transport
        return (
            transport
            if transport is not None and transport.alive and self._session_id and not self._closed
            else None
        )


__all__ = ["EVENT_STREAM_END", "ActiveTurn", "AgySession", "CancelReport", "SessionClosedError"]
