from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    AckSignal,
    SessionFailed,
    SessionStarted,
    StreamEnd,
    StreamEndReason,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.base_session import ActiveTurn, SessionBinding
from base.lm.harness.cancel import (
    CancelReport,
    Sweep,
    foreground_work,
    observed_cancel,
    unobserved_cancel,
)
from base.lm.harness.codex.app_server.admission import (
    observed_interrupt_target,
    rejection_reason,
)
from base.lm.harness.codex.app_server.commands import OpenCommands
from base.lm.harness.codex.app_server.config import CodexConfig
from base.lm.harness.codex.app_server.operations import (
    PendingCompact,
    compact_operation,
    pending_commands,
)
from base.lm.harness.codex.app_server.requests import (
    INITIALIZED,
    OpenedThread,
    answer_request,
    initialize_request,
    interrupt_request,
    open_thread_request,
    steer_request,
    turn_start_request,
)
from base.lm.harness.codex.app_server.transport import (
    AppServerTransport,
    OpeningNotifications,
    StdioAppServer,
    resolved_binary,
)
from base.lm.harness.codex.frames import (
    JsonObject,
    JsonRpcError,
    RequestParams,
    TransportClosedError,
    as_text,
)
from base.lm.harness.codex.probe import CodexAppServerProbe as CodexAppServerProbe
from base.lm.harness.codex.probe import (
    probe_account_and_models as probe_account_and_models,
)
from base.lm.harness.codex.session_events import CodexSessionEvents
from base.lm.harness.codex.subagents import SubagentThreads
from base.lm.harness.codex.turns import Inbound, TurnRecord
from base.lm.harness.delivery import HarnessInput, InputPhase, validated_batch
from base.lm.harness.process import (
    ChildProbe,
    snapshot,
    terminate,
    tool_snapshot,
    wait_gone,
)
from base.lm.harness.session import (
    EVENT_STREAM_END,
    BackgroundWork,
    SessionClock,
    SessionClosedError,
    SessionTotals,
)
from base.lm.harness.session.failure import (
    CompactWhileRunningError,
    HarnessCompactError,
    HarnessConfigurationError,
)
from base.log import logger

# meiva:note
# The three boundaries are the ones every harness bridge has, expressed in
# app-server terms. Ordinary inbound waits for `turn/completed`. Foreground
# input uses `turn/steer` with an active-turn precondition. One outbound queue
# preserves control events and may drop text deltas. Cancellation is `turn/interrupt` plus an
# assertion that the commands the turn spawned are gone, and `settled=None` when
# the app-server pid is unobservable — never a silent pass.
# meiva:link base/lm/harness/codex/docs/codex.md
CANCEL_POLL_SECONDS = 0.02


class CodexSession(CodexSessionEvents):
    harness = "codex"

    def __init__(
        self,
        config: CodexConfig,
        *,
        environ: Mapping[str, str],
        binding: SessionBinding,
        transport: AppServerTransport | None = None,
        probe: ChildProbe | None = None,
        clock: SessionClock,
    ) -> None:
        super().__init__(
            config,
            binding=binding,
            probe=probe,
            totals=SessionTotals(),
            clock=clock,
        )
        self._transport: AppServerTransport = transport or StdioAppServer(
            config.session_command(resolved_binary(config, environ)),
            cwd=config.cwd,
            environ=dict(environ),
            request_timeout=config.startup_timeout_seconds,
            agent_id=binding.agent_id,
            oom_score_adj=config.oom_score_adj,
        )
        self._home_environ = dict(environ)
        self._starting = False
        self._opening: OpeningNotifications | None = None
        self._early_notifications: list[tuple[Inbound, JsonObject]] = []
        self._records: dict[str, TurnRecord] = {}
        self._delivery_lock = asyncio.Lock()
        self._interrupting: set[str] = set()
        self._started = False
        self._commands = OpenCommands()
        self._subagents = SubagentThreads()
        self._app_server_gone = False
        self._start_tree: dict[int, str] = {}
        self._compact: PendingCompact | None = None

    async def start(self, *, resume: str | None = None, fork_from: str | None = None) -> None:
        if self._started:
            raise RuntimeError("session already started")
        if self._closed:
            raise SessionClosedError("session is closed")
        if resume is not None and fork_from is not None:
            raise ValueError("cannot set both resume and fork_from")
        opening = OpeningNotifications(self.config.max_buffered_events)
        self._opening = opening
        try:
            await self._open_thread(resume, opening, fork_from=fork_from)
        finally:
            self._opening = None

    async def _open_thread(
        self,
        resume: str | None,
        opening: OpeningNotifications,
        *,
        fork_from: str | None = None,
    ) -> None:
        _ = self._begin_generation()
        self._transport.on_notification(self._on_notification)
        self._transport.on_request(self._on_request)
        self._transport.on_closed(self._on_transport_closed)
        await self._transport.start()
        self._start_tree = snapshot(self._probe, self._transport.pid)
        await self._enter_tasks()
        self._started = True
        resolved_resume = None if fork_from is not None else await self._resolve_resume(resume)
        _ = await self._call(*initialize_request())
        await self._transport.notify(INITIALIZED)
        result = await self._open_or_resume(resolved_resume, fork_from=fork_from)
        opened = OpenedThread.of(
            result,
            resume=resolved_resume,
            model=self.config.model,
            cwd=str(self.config.cwd),
        )
        if fork_from is not None and (not opened.session_id or opened.session_id == fork_from):
            raise RuntimeError("codex thread/fork did not return a distinct child thread id")
        early = opening.frames()
        self._session_id = opened.session_id
        self._model = opened.model
        # meiva:note
        # Announce the opened thread before publishing its registry binding.
        self._emit(
            SessionStarted(
                session_id=opened.session_id, model=opened.model, cwd=opened.cwd, turn_id=None
            )
        )
        await self._bind()
        self._opening = None
        for method, params in early:
            self._on_notification(method, params)

    async def close(self, *, reason: str = "closed") -> None:
        if self._closed:
            return
        self._closed = True
        self._commands = OpenCommands()
        if self._active is not None:
            # The turn's start is about to be cancelled, and a delivery may be waiting for it.
            self._active.interrupt_ready.set()
        if self._compact is not None:
            self._compact.fail("Codex session closed during compaction")
        try:
            await self._close_tasks()
            await self._transport.close()
            self._exit_code = self._transport.returncode
        finally:
            self._finish_close(reason)

    @property
    def cli_pid(self) -> int | None:
        return self._transport.pid

    # meiva:note
    # An interrupt ends the turn's work, like a Meiva Harness agent's cancel: the commands the turn started
    # and still has running stop with it. `turn/interrupt` ends the turn but leaves the app-server's
    # `unified_exec` commands running, and the protocol has no request that stops one the model
    # started (`command/exec/terminate` answers only for a `command/exec` the client itself began,
    # and an item's `processId` is the app-server's own id, not an OS pid), so the adapter ends the
    # process tree: the tool processes that appeared since the turn began (`ChildProbe.tool_processes`),
    # SIGTERM then SIGKILL. A command of an earlier turn that outlived it (a background command, see
    # `commands.py`) was running at the baseline and is left alone, and so are the app-server's own
    # helpers, which are not tool processes. `settled` is whether that foreground work is gone.
    # meiva:link base/lm/harness/docs/harness.md
    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        ticket = await self._interrupt_target(turn_id)
        name = (
            ticket.provider_turn_id
            if ticket is not None
            else observed_interrupt_target(
                turn_id,
                open_turns=self._ledger.open_turns,
                observed=self._observed,
                interrupting=self._interrupting,
            )
        )
        if name is None or self._session_id is None:
            return unobserved_cancel(turn_id=turn_id)
        pid = self._transport.pid
        turn_id = ticket.turn_id if ticket is not None else self._ledger.local_turn(name)
        observed = tool_snapshot(self._probe, pid)
        spawned = foreground_work(observed, self._baseline)
        started = self._monotonic()
        self._interrupting.add(name)
        try:
            _ = await self._call(*interrupt_request(self._session_id, name))
        except Exception:
            self._interrupting.discard(name)
            if ticket is not None:
                ticket.interrupt_requested = False
            raise
        interrupt_ms = (self._monotonic() - started) * 1000.0
        if pid is None:
            return unobserved_cancel(turn_id=turn_id, interrupt_ms=interrupt_ms)
        stopping = self._monotonic()
        killed = await terminate(
            self._probe,
            [child for child in spawned if self._probe.is_alive(child)],
            grace_seconds=self.config.cancel_settle_seconds,
            poll_seconds=CANCEL_POLL_SECONDS,
            clock=self._clock,
        )
        gone, _ = await wait_gone(
            self._probe,
            spawned,
            timeout_seconds=self.config.cancel_settle_seconds,
            poll_seconds=CANCEL_POLL_SECONDS,
            clock=self._clock,
        )
        waited_ms = (self._monotonic() - stopping) * 1000.0
        return observed_cancel(
            turn_id=turn_id,
            interrupt_ms=interrupt_ms,
            pid=pid,
            cli_alive=self._probe.is_alive(pid),
            sweep=Sweep(
                observed=observed,
                spawned=spawned,
                gone=gone,
                waited_ms=waited_ms,
                alive=() if gone else [child for child in spawned if self._probe.is_alive(child)],
            ),
            killed=killed,
        )

    # meiva:note
    # Ask the app-server to compact the thread; waits for its compaction turn and item, refuses
    # while a turn runs, and never opens, settles or bills a harness turn.
    # meiva:link base/lm/harness/codex/docs/codex.md
    async def compact(self) -> None:
        if self._closed:
            raise SessionClosedError("session is closed")
        if not self._started or self._session_id is None:
            raise SessionClosedError("session is not started")
        if self._active is not None or self._observed_name() is not None:
            raise CompactWhileRunningError("Codex cannot compact while a turn is running")
        if self._compact is not None:
            raise HarnessCompactError("Codex compaction is already in progress")
        pending = PendingCompact()
        self._compact = pending
        try:
            await compact_operation(self._call, self._session_id, pending)
        finally:
            if self._compact is pending:
                self._compact = None

    def _observed_name(self) -> str | None:
        return next(
            (name for name, local in self._ledger.open_turns.items() if local in self._observed),
            None,
        )

    def _steer_target(self, expected: str | None = None) -> tuple[str, str] | None:
        thread_id = self._session_id
        if self._closed or self._starting or not thread_id:
            return None
        ticket = self._active
        if ticket is not None:
            if (
                expected not in (None, ticket.turn_id)
                or ticket.interrupt_requested
                or not ticket.provider_turn_id
            ):
                return None
            return thread_id, ticket.provider_turn_id
        name = observed_interrupt_target(
            expected,
            open_turns=self._ledger.open_turns,
            observed=self._observed,
            interrupting=self._interrupting,
        )
        if name is None:
            return None
        return thread_id, name

    # meiva:note
    # Hand a batch to the foreground, in order. Each input either joins the running turn
    # (`turn/steer`, whichever turn is running — ours or one the server began) or, when none runs,
    # begins one (`turn/start`); both carry the input's key as `clientUserMessageId`, which the server
    # echoes on the `userMessage` item that puts it in the model's context. The receipt of the request
    # is the first acknowledgement, that item is the second, and a turn that ends without it has lost the
    # input. A refusal (`no active turn to steer`) is a fact about the input, so it becomes an event, and
    # once one input is refused the rest of the batch is refused with it, so order is never inverted.
    # meiva:link base/lm/harness/docs/delivery.md
    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        batch = validated_batch(inputs)
        if self._closed:
            raise SessionClosedError("session is closed")
        for entry in batch:
            self._ledger = self._ledger.sent(entry.key)
        async with self._delivery_lock:
            for index, entry in enumerate(batch):
                if not await self._deliver_one(entry):
                    for later in batch[index + 1 :]:
                        self._apply(
                            self._ledger.rejected(later.key, "an earlier input was rejected")
                        )
                    return

    async def steer(self, command: SteerCommand) -> bool:
        async with self._delivery_lock:
            if (
                self.generation != command.generation
                or (target := self._steer_target(command.turn_id)) is None
            ):
                return False
            self._ledger = self._ledger.sent(command.input.key)
            _ = await self._steer_input(command.input, *target)
            return True

    async def _deliver_one(self, item: HarnessInput) -> bool:
        ticket = self._active
        if ticket is not None:
            _ = await ticket.interrupt_ready.wait()
        if self._closed:
            raise SessionClosedError("session is closed")
        target = self._steer_target()
        if target is not None:
            return await self._steer_input(item, *target)
        if self._idle():
            return await self._start_input(item)
        self._apply(self._ledger.rejected(item.key, "the foreground is not accepting input"))
        return False

    async def _start_input(self, item: HarnessInput) -> bool:
        turn = self._start_input_turn(item)
        _ = await turn.interrupt_ready.wait()
        return self._ledger.phase(item.key) is not InputPhase.REJECTED

    async def _steer_input(self, item: HarnessInput, thread_id: str, turn_name: str) -> bool:
        self._ledger = self._ledger.scoped(item.key, turn_name)
        try:
            response = await self._call(*steer_request(thread_id, turn_name, item))
        except JsonRpcError as exc:
            reason = rejection_reason(exc.code, exc.message)
            if reason is None:
                raise
            self._apply(self._ledger.rejected(item.key, reason))
            return False
        if response.get("turnId") != turn_name:
            raise RuntimeError("Codex steer response did not name the expected turn")
        self._apply(self._ledger.received(item.key, AckSignal.STRONG))
        return True

    async def _begin(self, ticket: ActiveTurn) -> None:
        ticket.started_at = self._monotonic()
        self._baseline = tool_snapshot(self._probe, self._transport.pid)
        key = ticket.input_key
        if self._ledger.phase(key) in (None, InputPhase.REJECTED, InputPhase.LOST):
            self._ledger = self._ledger.sent(key)
        item = HarnessInput(key, ticket.blocks)
        # meiva:note
        # `turn/started` can beat this response and supply the interrupt target.
        # Activity waits for the response to certify its Meiva Harness turn id.
        # meiva:link base/lm/harness/docs/attribution.md
        self._starting = True
        try:
            result = await self._call(
                *turn_start_request(
                    self._session_id,
                    item,
                    model=self.config.model,
                    reasoning_effort=self.config.reasoning_effort,
                    service_tier=self.config.service_tier,
                )
            )
        except Exception as exc:
            self._starting_failed(ticket, key, exc)
            return
        finally:
            self._starting = False
            early, self._early_notifications = self._early_notifications, []
        if self._active is not ticket:
            return
        if not self._bind_turn(ticket, result, starting=True):
            self._fail_turn(ticket, RuntimeError("Codex turn/start response did not name a turn"))
            return
        name = ticket.provider_turn_id or ""
        self._ledger = self._ledger.bind_turn(name, ticket.turn_id).scoped(key, name)
        self._emit(
            TurnStarted(
                ticket.turn_id, TurnOrigin.INPUT, (key,), self.generation, provider_turn_id=name
            )
        )
        self._apply(self._ledger.received(key, AckSignal.STRONG))
        for message, params in early:
            self._dispatch_notification(message, params)

    def _starting_failed(self, ticket: ActiveTurn, key: str, exc: Exception) -> None:
        if isinstance(exc, JsonRpcError):
            reason = rejection_reason(exc.code, exc.message)
            if reason is not None:
                self._apply(self._ledger.rejected(key, reason))
        self._fail_turn(ticket, exc)

    def background_work(self) -> BackgroundWork:
        if self._closed or self._app_server_gone:
            return BackgroundWork()
        now = self._clock.now().timestamp()
        return BackgroundWork(
            (
                *pending_commands(
                    self._commands.items,
                    pid=self._transport.pid,
                    probe=self._probe,
                    start_tree=self._start_tree,
                ),
                *self._subagents.background(now),
                *self._observed_turn_items(),
            )
        )

    def _on_request(self, method: str, params: JsonObject) -> JsonObject:
        if method == "mcpServer/elicitation/request":
            logger.warning(
                "Declining unsupported Codex MCP elicitation request (server={}, mode={})",
                as_text(params.get("serverName")) or "unknown",
                as_text(params.get("mode")) or "unknown",
                agent_id=self.agent_id,
                harness="codex",
            )
        answer = answer_request(method, params, decision=self.config.approval_decision)
        local = self._running_turn_id()
        if answer.denial is not None and local is not None:
            self._records[local] = self._turn_record(local).with_denial(answer.denial)
        return answer.answer

    def _running_turn_id(self) -> str | None:
        if self._active is not None:
            return self._active.turn_id
        name = self._observed_name()
        return self._ledger.local_turn(name)

    # meiva:note
    # The app-server is gone: no turn it ran can end any more and no acknowledgement can arrive. The
    # turns it began on its own are dropped with it. An input it had received but not put in the
    # context is not declared lost here — the process dying says nothing about whether the thread
    # recorded it — and is left for reconciliation against the rollout. Nothing it ran is held any more:
    # `background_work()` reports none (a dead app-server must not keep a runtime from being evicted),
    # while the record keeps what was pending, so the next session tells the agent it was lost.
    # meiva:link base/lm/harness/docs/delivery.md
    def _on_transport_closed(self, reason: str) -> None:
        if self._closed:
            return
        if self._compact is not None:
            self._compact.fail(f"Codex app-server closed during compaction: {reason}")
        self._observed.clear()
        self._app_server_gone = True
        code = self._transport.returncode
        category = (
            self._transport.stream_end_reason
            if isinstance(self._transport, StdioAppServer)
            else StreamEndReason.UNKNOWN_EOF
        )
        if code not in (None, 0):
            category = StreamEndReason.PROCESS_ERROR
        self._emit(
            SessionFailed(
                f"app-server: {reason} (exit code: {code})",
                StreamEnd(category, generation=self.generation, exit_code=code),
            )
        )
        self._fail_active(TransportClosedError(reason))

    async def _open_or_resume(
        self, resume: str | None, *, fork_from: str | None = None
    ) -> JsonObject:
        try:
            return await self._call(*open_thread_request(resume, self.config, fork_from=fork_from))
        except JsonRpcError as error:
            target = fork_from or resume
            if target is None or f"no rollout found for thread id {target}" not in error.message:
                raise
            action = "fork" if fork_from is not None else "resume"
            raise HarnessConfigurationError(f"codex cannot {action} the thread: {error}") from error

    async def _call(self, method: str, params: RequestParams) -> JsonObject:
        return await self._transport.request(
            method, params, timeout=self.config.startup_timeout_seconds
        )


__all__ = [
    "CANCEL_POLL_SECONDS",
    "EVENT_STREAM_END",
    "ActiveTurn",
    "CancelReport",
    "CodexSession",
    "SessionClosedError",
    "SessionTotals",
]
