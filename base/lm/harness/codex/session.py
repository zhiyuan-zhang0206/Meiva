from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from base.host.env.harness_binaries import resolve_harness_binary
from base.lm.harness.base_session import ActiveTurn, BaseHarnessSession, SessionBinding
from base.lm.harness.cancel import (
    CancelReport,
    Sweep,
    foreground_work,
    observed_cancel,
    spawned_since,
    unobserved_cancel,
)
from base.lm.harness.codex.admission import observed_turn_name, rejection_reason
from base.lm.harness.codex.auth import build_env
from base.lm.harness.codex.commands import OpenCommands
from base.lm.harness.codex.config import CodexConfig
from base.lm.harness.codex.fork import clone_codex, fork_source_available
from base.lm.harness.codex.frames import (
    JsonObject,
    JsonRpcError,
    RequestParams,
    TransportClosedError,
    as_object,
    as_text,
)
from base.lm.harness.codex.mapping import (
    item_event,
    text_delta,
    usage_from,
)
from base.lm.harness.codex.operations import compact_thread, context_usage_from
from base.lm.harness.codex.probe import CodexAppServerProbe as CodexAppServerProbe
from base.lm.harness.codex.probe import probe_account_and_models as probe_account_and_models
from base.lm.harness.codex.reconciliation.rollout import codex_home, reconcile_inputs
from base.lm.harness.codex.requests import (
    INITIALIZED,
    OpenedThread,
    answer_request,
    initialize_request,
    interrupt_request,
    open_thread_request,
    steer_request,
    turn_start_request,
)
from base.lm.harness.codex.subagents import SubagentThreads
from base.lm.harness.codex.transport import AppServerTransport, StdioAppServer
from base.lm.harness.codex.turns import (
    Inbound,
    NotificationKind,
    TurnRecord,
    binding,
    error_report,
    inbound,
    item,
    settle,
    unclaimed_text,
)
from base.lm.harness.delivery import HarnessInput, InputPhase, Reconciliation, validated_batch
from base.lm.harness.events import (
    AckSignal,
    AssistantText,
    HarnessCause,
    InterruptConfirmed,
    SessionFailed,
    SessionStarted,
    StreamEnd,
    StreamEndReason,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
    UnsolicitedOutput,
)
from base.lm.harness.process import (
    ChildProbe,
    settle_close,
    snapshot,
    terminate,
    tool_snapshot,
    wait_gone,
    watch_tree,
)
from base.lm.harness.session import (
    EVENT_STREAM_END,
    BackgroundItem,
    BackgroundWork,
    ResumeIdentityMismatchError,
    SessionClock,
    SessionClosedError,
    SessionTotals,
)

# meiva:note
# The three boundaries are the ones every harness bridge has, expressed in
# app-server terms. Ordinary inbound waits for `turn/completed`. Foreground
# input uses `turn/steer` with an active-turn precondition. One outbound queue
# preserves control events and may drop text deltas. Cancellation is `turn/interrupt` plus an
# assertion that the commands the turn spawned are gone, and `settled=None` when
# the app-server pid is unobservable — never a silent pass.
# meiva:link base/lm/harness/codex/docs/codex.md
CANCEL_POLL_SECONDS = 0.02


# meiva:note
# The CLI this session spawns, resolved through the directories a harness installs into as well as
# PATH: the session environment it is handed need not carry a PATH at all, and a bare name would
# then resolve against the OS default (#5491).
# meiva:link base/lm/harness/docs/harness.md
def resolved_binary(
    config: CodexConfig, environ: Mapping[str, str], *, bin_dirs: Sequence[str] | None = None
) -> str:
    return resolve_harness_binary(config.binary, path_env=environ.get("PATH"), bin_dirs=bin_dirs)


@dataclass(slots=True)
class _OpeningNotifications:
    limit: int
    _frames: list[tuple[str, JsonObject]] = field(default_factory=list)
    _overflow: bool = False

    def append(self, method: str, params: JsonObject) -> None:
        if len(self._frames) >= self.limit:
            self._overflow = True
            return
        self._frames.append((method, params))

    def frames(self) -> list[tuple[str, JsonObject]]:
        if self._overflow:
            raise RuntimeError("too many notifications before the Codex thread was opened")
        return self._frames


class CodexSession(BaseHarnessSession[CodexConfig]):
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
        child_env = build_env(environ, api_key_mode=config.api_key_mode)
        self._transport: AppServerTransport = transport or StdioAppServer(
            config.session_command(resolved_binary(config, environ)),
            cwd=config.cwd,
            environ=child_env,
            request_timeout=config.startup_timeout_seconds,
            agent_id=binding.agent_id,
            oom_score_adj=config.oom_score_adj,
        )
        self._home_environ = dict(environ)
        self._starting = False
        self._opening: _OpeningNotifications | None = None
        self._early_notifications: list[tuple[Inbound, JsonObject]] = []
        self._records: dict[str, TurnRecord] = {}
        self._inherited_turns: frozenset[str] = frozenset()
        self._delivery_lock = asyncio.Lock()
        self._interrupting: set[str] = set()
        self._started = False
        self._commands = OpenCommands()
        self._subagents = SubagentThreads()
        self._app_server_gone = False
        self._start_tree: dict[int, str] = {}
        self._opened_rollout_path: str | None = None

    def _read_records(
        self, session_id: str, keys: Sequence[str]
    ) -> dict[str, Reconciliation] | None:
        return reconcile_inputs(codex_home(self._home_environ), session_id, keys)

    async def start(self, *, resume: str | None = None) -> None:
        if self._started:
            raise RuntimeError("session already started")
        if self._closed:
            raise SessionClosedError("session is closed")
        opening = _OpeningNotifications(self.config.max_buffered_events)
        self._opening = opening
        try:
            await self._open_thread(resume, opening)
        finally:
            self._opening = None

    async def _open_thread(self, resume: str | None, opening: _OpeningNotifications) -> None:
        _ = self._begin_generation()
        self._transport.on_notification(self._on_notification)
        self._transport.on_request(self._on_request)
        self._transport.on_closed(self._on_transport_closed)
        await self._transport.start()
        self._start_tree = snapshot(self._probe, self._transport.pid)
        await self._enter_tasks()
        self._started = True
        resolved_resume = await self._resolve_resume(resume)
        evidence = await self._known_clone(resolved_resume)
        origin = None if evidence is not None else self._fork_origin(resolved_resume)
        if self.config.workspace_policy is not None and any((evidence, origin)):
            raise ValueError("Codex managed workspaces require an ordinary thread")
        initialized = await self._call(
            *initialize_request(experimental_api=any((origin, self.config.workspace_policy)))
        )
        await self._transport.notify(INITIALIZED)
        if origin is not None:
            version = as_text(initialized.get("userAgent"))
            if version is None:
                raise RuntimeError("Codex initialize did not report a provider version")
            evidence = await clone_codex(
                self._call,
                self._clone_journal(origin),
                codex_home(self._home_environ),
                origin,
                version=version,
            )
        newly_bound = False
        if evidence is not None:
            self._inherited_turns = frozenset(
                turn for turn, item_id in evidence.context.inherited_ids if not item_id
            )
            if resolved_resume is None:
                resolved_resume = await self._bind_clone(evidence)
                newly_bound = True
        opened = await self._open_configured_thread(resolved_resume)
        if evidence is not None and opened.session_id != evidence.context.child_session_id:
            raise RuntimeError("Codex resumed a different thread from the sealed clone")
        early = opening.frames()
        self._session_id = opened.session_id
        self._model = opened.model
        self._opened_rollout_path = opened.rollout_path
        # meiva:note
        # Announce the opened thread before publishing its registry binding.
        self._emit(
            SessionStarted(
                session_id=opened.session_id, model=opened.model, cwd=opened.cwd, turn_id=None
            )
        )
        if not newly_bound:
            await self._bind()
        self._opening = None
        for method, params in early:
            self._on_notification(method, params)

    async def _open_configured_thread(self, resume: str | None) -> OpenedThread:
        policy, cwd = self.config.workspace_policy, str(self.config.cwd)
        if policy is not None:
            policy.verify_configuration(await self._call("config/read", {"cwd": cwd}))
        result = await self._call(*open_thread_request(resume, self.config))
        opened = OpenedThread.of(result, resume=resume, model=self.config.model, cwd=cwd)
        if policy is not None:
            if resume is not None and opened.session_id != resume:
                raise ResumeIdentityMismatchError("Codex opened another thread")
            policy.verify_thread(result, resume=resume, model=self.config.model)
        return opened

    async def close(self, *, reason: str = "closed") -> None:
        if self._closed:
            return
        self._closed = True
        pid = self._transport.pid
        observable = pid is not None and self._probe.started_at(pid) is not None
        watched = watch_tree(self._probe, pid)
        self._commands = OpenCommands()
        await self._close_tasks()
        await self._transport.close()
        self._exit_code = self._transport.returncode
        settled = await settle_close(
            self._probe,
            watched,
            "codex",
            self.config.cancel_settle_seconds,
            agent_id=self.agent_id,
            clock=self._clock,
        )
        self._close_isolated = settled if observable else None
        self._finish_close(reason)

    @property
    def opened_rollout_path(self) -> str | None:
        return self._opened_rollout_path

    @property
    def cli_pid(self) -> int | None:
        return self._transport.pid

    # meiva:note
    # A turn the server began on its own can be interrupted too: when no ticket of ours runs, the
    # running observed turn is the foreground. A caller that names a turn id must name that one.
    def _observed_interrupt(self, turn_id: str | None) -> str | None:
        name = self._observed_name()
        if name is None or name in self._interrupting:
            return None
        if turn_id is not None and self._ledger.local_turn(name) != turn_id:
            return None
        return name

    # meiva:note
    # An interrupt ends the turn's work, like a native agent's cancel: the commands the turn started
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
        name = ticket.provider_turn_id if ticket is not None else self._observed_interrupt(turn_id)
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
    # Ask the app-server to compact the thread; completion is the existing `contextCompaction`
    # item mapping to `ContextCompacted`.
    # meiva:link base/lm/harness/codex/docs/codex.md
    async def compact(self) -> None:
        if self._closed:
            raise SessionClosedError("session is closed")
        if not self._started or self._session_id is None:
            raise SessionClosedError("session is not started")
        await compact_thread(self._call, self._session_id)

    def _observed_name(self) -> str | None:
        for name, local in self._ledger.open_turns.items():
            if local in self._observed:
                return name
        return None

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
        name = self._observed_name() if expected is None else None
        if name is None or name in self._interrupting:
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

    async def steer(self, entry: HarnessInput, turn_id: str, generation: int) -> bool:
        async with self._delivery_lock:
            if self.generation != generation or (target := self._steer_target(turn_id)) is None:
                return False
            self._ledger = self._ledger.sent(entry.key)
            return await self._steer_input(entry, *target)

    async def _deliver_one(self, item: HarnessInput) -> bool:
        ticket = self._active
        if ticket is not None:
            _ = await ticket.interrupt_ready.wait()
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
        # Activity waits for the response to certify its native turn id.
        # meiva:link base/lm/harness/docs/attribution.md
        self._starting = True
        try:
            result = await self._call(
                *turn_start_request(
                    self._session_id,
                    item,
                    model=self.config.model,
                    reasoning_effort=self.config.reasoning_effort,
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

    def _bind_turn(self, ticket: ActiveTurn, announce: RequestParams, *, starting: bool) -> bool:
        bound = binding(announce, previous=ticket.provider_turn_id, starting=starting)
        if bound is None:
            return False
        if bound.discard:
            # meiva:note
            # A name that changed mid-turn is the provider replaying another turn's
            # transcript: the partial state gathered under the old name is not ours.
            # meiva:link base/lm/harness/docs/attribution.md
            _ = self._records.pop(ticket.turn_id, None)
        ticket.provider_turn_id = bound.name
        ticket.interrupt_ready.set()
        return True

    def _on_notification(self, method: str, params: JsonObject) -> None:
        if self._opening is not None and as_text(params.get("threadId")) is not None:
            self._opening.append(method, params)
            return
        now = self._clock.now().timestamp()
        self._subagents = self._subagents.learned(
            method, params, session_id=self._session_id, now=now
        )
        message = inbound(method, params, session_id=self._session_id)
        if message is None or message.turn_id in self._inherited_turns:
            return
        if self._starting and message.kind is not NotificationKind.TURN_STARTED:
            self._buffer_early_notification(message, params)
            return
        self._dispatch_notification(message, params)

    def _buffer_early_notification(self, message: Inbound, params: JsonObject) -> None:
        if not message.turn_id or params.get("threadId") != self._session_id:
            return
        if (
            message.kind is NotificationKind.TEXT_DELTA
            and len(self._early_notifications) >= self.config.max_buffered_events
        ):
            self._dropped_deltas += 1
            return
        self._early_notifications.append((message, params))

    def _dispatch_notification(self, message: Inbound, params: JsonObject) -> None:
        match message.kind:
            case NotificationKind.TEXT_DELTA:
                self._on_text_delta(message, params)
            case NotificationKind.ITEM_STARTED | NotificationKind.ITEM_COMPLETED:
                self._on_item(message, params)
            case NotificationKind.USAGE:
                self._on_usage(message, params)
            case NotificationKind.TURN_STARTED:
                self._on_turn_started(params)
            case NotificationKind.TURN_COMPLETED:
                self._on_turn_completed(message)
            case NotificationKind.ERROR:
                self._on_error(params)

    # meiva:note
    # The local turn id a provider turn name belongs to: the running ticket's own turn (it may still
    # hold the name only provisionally, see `_bind_turn`), or a turn the server began on its own that
    # `turn/started` made known. A name that is neither is another turn's speech and belongs to no
    # turn here, so a late frame of a turn that already ended never lands on the next one.
    # meiva:link base/lm/harness/docs/delivery.md
    def _attribute(self, name: str | None) -> str | None:
        ticket = self._claim(name)
        if ticket is not None:
            return ticket.turn_id
        return self._ledger.local_turn(name)

    def _on_text_delta(self, message: Inbound, params: JsonObject) -> None:
        local = self._attribute(message.turn_id)
        if local is None:
            return
        record = self._turn_record(local)
        direct = message.explicit_parent_scope and self._claim(message.turn_id) is not None
        final_reply = direct and as_text(params.get("itemId")) in record.final_reply_blocks
        for event in text_delta(params, turn_id=local, final_reply=final_reply):
            self._emit(event)

    def _on_item(self, message: Inbound, params: JsonObject) -> None:
        phase = "completed" if message.kind is NotificationKind.ITEM_COMPLETED else "started"
        self._commands = self._commands.seen(phase, message.turn_id, as_object(params.get("item")))
        local = self._attribute(message.turn_id)
        if local is None:
            return
        if message.explicit_parent_scope and self._claim(message.turn_id) is not None:
            self._records[local] = self._turn_record(local).with_reply_item(message.kind, params)
        step = item(message.kind, params)
        if step.user_message_key is not None and params.get("threadId") == self._session_id:
            self._apply(self._ledger.in_context(step.user_message_key, local))
        if step.text is not None:
            record = self._turn_record(local).with_text(step.text, final=step.final)
            self._records[local] = record
            block = as_text(as_object(params.get("item")).get("id")) or None
            self._emit(AssistantText(local, step.text, block=block))
        for event in item_event(params, phase=step.phase, turn_id=local):
            self._emit(event)

    def _on_usage(self, message: Inbound, params: JsonObject) -> None:
        local = self._attribute(message.turn_id)
        if local is None:
            return
        self._records[local] = self._turn_record(local).with_usage(usage_from(params))
        if (usage := context_usage_from(params, turn_id=local)) is not None:
            self._emit(replace(usage, generation=self.generation))

    # meiva:note
    # An error the server will not retry, on a turn this session is not running, is
    # news about the provider rather than a verdict on our turn. It reaches the sink
    # instead of ending a wait it has nothing to do with (#5663).
    # meiva:link base/lm/harness/docs/attribution.md
    def _on_error(self, params: JsonObject) -> None:
        report = error_report(params)
        if report is None:
            return
        local = self._attribute(report.turn_id)
        if local is None:
            self._unsolicited(UnsolicitedOutput(source="error", text=report.text))
            return
        if report.code != "usageLimitExceeded":
            self._emit(TurnFaulted(turn_id=local, error=report.text))

    # meiva:note
    # `turn/started` names the turn the server is about to run, and it can arrive
    # before `turn/start` has answered. Only a turn this session is in the middle
    # of starting may provisionally take the name so interruption can target it. A turn
    # that starts while this session has none of its own running is the server's: a
    # background wake-up, a queued message. It is observed as a turn of its own, so its
    # text and tools are attributed to it and the next turn we submit waits for it.
    # meiva:link base/lm/harness/docs/delivery.md
    def _on_turn_started(self, params: JsonObject) -> None:
        ticket = self._active
        if ticket is not None:
            _ = self._bind_turn(ticket, params, starting=self._starting)
            return
        name = observed_turn_name(params)
        if name is None or name in self._ledger.open_turns or self._closed:
            return
        local = self._mint_turn_id()
        self._ledger = self._ledger.bind_turn(name, local)
        self._observed.add(local)
        self._baseline = tool_snapshot(self._probe, self._transport.pid)
        self._emit(
            TurnStarted(
                local,
                TurnOrigin.HARNESS,
                (),
                self.generation,
                cause=HarnessCause.UNKNOWN,
                detail="turn/started",
                provider_turn_id=name,
            )
        )

    def _on_turn_completed(self, message: Inbound) -> None:
        name = message.turn_id
        survived = message.turn.get("status") == "completed"
        self._commands = self._commands.turn_ended(name, survived=survived)
        ticket = self._claim(name)
        local = ticket.turn_id if ticket is not None else self._ledger.local_turn(name)
        if local is None:
            # meiva:note
            # A completion for a turn this session did not run: a turn an earlier session ran and
            # the served transcript replays, or work the server did without announcing it. It is
            # neither our boundary nor a failure, and its reply is content the agent has not
            # read — so it goes to the sink the way any other inbound does (#5663).
            # meiva:link base/lm/harness/docs/attribution.md
            self._unsolicited(
                UnsolicitedOutput(source="turn/completed", text=unclaimed_text(message.turn))
            )
            return
        provider_name = name or ""
        self._apply(self._ledger.lose_unsettled(provider_name))
        self._ledger, first = self._ledger.end_turn(provider_name)
        if first is None:
            return
        settlement = settle(
            turn_id=local,
            session_id=self._session_id,
            turn=message.turn,
            record=self._turn_record(local),
            totals=self._totals,
        )
        _ = self._records.pop(local, None)
        self._totals = settlement.totals
        self._interrupting.discard(provider_name)
        completed = replace(settlement.completed, generation=self.generation)
        self._emit(completed)
        if completed.interrupted:
            self._emit(InterruptConfirmed(local, self.generation))
        if ticket is not None:
            self._complete(ticket)
        else:
            self._observed.discard(local)

    # meiva:note
    # A command item still `inProgress` is pending only while the process tree agrees: the
    # app-server's descendants beyond those it had when it started. An app-server whose tree
    # cannot be observed (no pid) is taken at its word, because forgetting a live command is the
    # failure this exists to prevent.
    # meiva:link base/lm/harness/codex/docs/codex.md
    def _pending_commands(self) -> tuple[BackgroundItem, ...]:
        items = self._commands.items
        pid = self._transport.pid
        if not items or pid is None:
            return items
        grown = spawned_since(snapshot(self._probe, pid), self._start_tree)
        return items if grown else ()

    def background_work(self) -> BackgroundWork:
        if self._closed or self._app_server_gone:
            return BackgroundWork()
        now = self._clock.now().timestamp()
        return BackgroundWork(
            (
                *self._pending_commands(),
                *self._subagents.background(now),
                *self._observed_turn_items(),
            )
        )

    def _on_request(self, method: str, params: JsonObject) -> JsonObject:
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

    def _turn_record(self, turn_id: str) -> TurnRecord:
        return self._records.get(turn_id) or TurnRecord()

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
    "fork_source_available",
]
