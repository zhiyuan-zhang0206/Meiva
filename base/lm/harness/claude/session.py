from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from functools import partial
from typing import assert_never

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    AckSignal,
    ContextCompacted,
    HarnessCause,
    InterruptConfirmed,
    RateLimitObserved,
    SessionFailed,
    SessionStarted,
    StreamEnd,
    StreamEndReason,
    ToolResult,
    ToolUse,
    TurnOrigin,
    TurnStarted,
    UnsolicitedOutput,
    eof_reason,
)
from base.clock.recurring import cron_fire_after
from base.host.boundary.json_values import is_object_dict
from base.host.env.process_lifecycle import ProcessKind, stop_plan
from base.host.env.processes import closed_cli_environment
from base.lm.harness.base_session import (
    EVENT_STREAM_END,
    BaseHarnessSession,
    SessionBinding,
    SessionClock,
    wait_compact_completion,
)
from base.lm.harness.cancel import (
    CancelReport,
    Sweep,
    foreground_work,
    observed_cancel,
    unobserved_cancel,
)
from base.lm.harness.claude.client import (
    ClaudeTransportFactory,
    ClaudeTransportProtocol,
    initialized_subscription_account,
    unmounted_servers,
)
from base.lm.harness.claude.config import BridgeConfig
from base.lm.harness.claude.context import ContextMeter
from base.lm.harness.claude.delivery import (
    OpenTurn,
    compact_message,
    harness_cause,
    key_uuid,
    user_message,
)
from base.lm.harness.claude.fields import origin_kind, task_id
from base.lm.harness.claude.frames import TransportClosedError
from base.lm.harness.claude.inbound import (
    AwaitedAnswer,
    BackgroundTasks,
    MessageKind,
    ScheduledWork,
    assistant_texts,
    counts_as_step,
    cron_zone_name,
    is_tool_result,
    message_kind,
    started_identity,
)
from base.lm.harness.claude.mapping import (
    ResultFields,
    StreamedMessage,
    is_subagent_message,
    map_message,
    parse_assistant_error,
    parse_result,
    task_update_status,
)
from base.lm.harness.claude.options import build_child_env, build_cli_args
from base.lm.harness.claude.settle import PendingCompact, RunningTurn, settle_result
from base.lm.harness.claude.transcript.window import OpeningInputRecord
from base.lm.harness.claude.transport import ClaudeSubprocessTransport
from base.lm.harness.delivery import HarnessInput, InputPhase, validated_batch
from base.lm.harness.faults import session_recycle_reason
from base.lm.harness.process import (
    ChildProbe,
    apply_process_oom_score_adj,
    tool_snapshot,
    wait_gone,
)
from base.lm.harness.session import (
    BackgroundItem,
    BackgroundKind,
    BackgroundWork,
    SessionClosedError,
    describe,
)
from base.lm.harness.session.failure import (
    CompactWhileRunningError,
    HarnessCompactError,
    HarnessConfigurationError,
)
from base.log import logger

# meiva:note
# Claude supplies turn evidence through live events or a recorded opening input.
# meiva:link base/lm/harness/claude/docs/claude.md
CANCEL_POLL_SECONDS = 0.02
# meiva:note
# How long a session that saw an idle task notification keeps claiming work while it waits for the
# CLI's own turn over it. Two minutes is several times the recorded wait (one model call, about 15 s
# including the CLI's own nudge) and short enough that a notification the CLI never answers costs one
# extra idle TTL at most.
# meiva:link base/lm/harness/claude/docs/background-tasks.md
ANSWER_WAIT_SECONDS = 120.0


class ClaudeSession(BaseHarnessSession[BridgeConfig]):
    harness = "claude_code"

    def __init__(
        self,
        config: BridgeConfig,
        *,
        environ: Mapping[str, str],
        binding: SessionBinding,
        transport_factory: ClaudeTransportFactory | None = None,
        probe: ChildProbe | None = None,
        clock: SessionClock,
    ) -> None:
        super().__init__(config, binding=binding, probe=probe, clock=clock)
        self._transport_factory = transport_factory
        self._environ = dict(environ)
        self._transport: ClaudeTransportProtocol | None = None
        self._subscription_account_key: str | None = None
        self._resume_candidate: str | None = None
        self._cli_pid: int | None = None
        self._background = BackgroundTasks()
        self._claimed_by_background: frozenset[int] = frozenset()
        self._scheduled = ScheduledWork()
        self._open: OpenTurn | None = None
        self._streamed = StreamedMessage()
        self._uuid_keys: dict[str, str] = {}
        self._echo_seen = False
        self._answering: tuple[AwaitedAnswer, ...] = ()
        self._auth_invalidated = False
        self._context = ContextMeter()
        self._compact: PendingCompact | None = None
        self._unmounted: tuple[tuple[str, str], ...] = ()
        self._cli_cost: float | None = 0.0

    async def start(self, *, resume: str | None = None) -> None:
        if self._transport is not None:
            raise RuntimeError("session already started")
        if self._closed:
            raise SessionClosedError("session is closed")
        resume = await self._resolve_resume(resume)
        _ = self._begin_generation()
        self._resume_candidate = resume
        self._cli_cost = 0.0 if resume is None else None
        transport = self._build_transport(resume)
        try:
            await transport.start()
            info = await _initialize(transport, resume)
        except BaseException:
            await _close_quietly(transport)
            self._exit_code = transport.returncode
            raise
        self._transport = transport
        self._subscription_account_key = initialized_subscription_account(info)
        self._cli_pid = transport.pid
        _ = apply_process_oom_score_adj(self._cli_pid, self.config.oom_score_adj, probe=self._probe)
        await self._enter_tasks()
        self._reader = self._spawn(self._read_loop())

    async def close(self, *, reason: str = "closed") -> None:
        if self._closed:
            return
        self._closed = True
        transport, live = self._transport, list(self._background.open_task_ids)
        self._background = BackgroundTasks()
        self._scheduled = ScheduledWork()
        self._open = None
        if self._compact is not None:
            self._compact.fail("Claude session closed during compaction")
        try:
            if transport is not None and live:
                plan = stop_plan(ProcessKind.EXTERNAL_CLI, harness="claude_code")
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(plan.request_grace_s):
                        await self._stop_while_read(transport, live)
            await self._close_tasks()
        finally:
            # Also when the caller is cancelled: a second `close` does nothing.
            try:
                if transport is not None:
                    await transport.close()
                    self._exit_code = transport.returncode
            finally:
                self._finish_close(reason)

    async def _stop_while_read(
        self, transport: ClaudeTransportProtocol, task_ids: list[str]
    ) -> None:
        reader = self._reader
        if reader is None or reader.done():
            return
        async with asyncio.TaskGroup() as group:
            stops = group.create_task(_ask_stops(transport, task_ids))
            _ = await asyncio.wait({stops, reader}, return_when=asyncio.FIRST_COMPLETED)
            if not stops.done():
                _ = stops.cancel()

    @property
    def cli_pid(self) -> int | None:
        return self._cli_pid

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        for entry in validated_batch(inputs):
            await self._send(entry)

    async def steer(self, command: SteerCommand) -> bool:
        if accepted := (self._open_id(), self.generation) == (command.turn_id, command.generation):
            await self._send(command.input)
        return accepted

    def _send_scope(self) -> str | None:
        if (open_turn := self._open) is not None:
            return open_turn.turn_id
        if self._ledger.keys_in(InputPhase.SENT) or self._ledger.keys_in(InputPhase.RECEIVED):
            return "unsettled-inputs"
        return None

    async def _send(self, entry: HarnessInput) -> None:
        sequence = self._turn_seq
        record = await self._capture_opening_record() if self._send_scope() is None else None
        if self._closed:
            raise SessionClosedError("session is closed")
        if self._auth_invalidated:
            raise SessionClosedError("Claude session authentication failed; start a new session")
        transport = self._require_transport()
        scope = self._send_scope()
        self._ledger = self._ledger.sent(entry.key, scope=scope)
        wire_id = key_uuid(entry.key)
        self._uuid_keys[wire_id] = entry.key
        try:
            await transport.write(user_message(entry))
        except Exception:
            self._apply(self._ledger.lost(entry.key))
            raise
        submitted_at = self._monotonic()
        self._apply(self._ledger.received(entry.key, AckSignal.WEAK))
        if record is not None and scope is None and not self._answering:
            _ = self._spawn(self._observe_opening_record(record, entry.key, sequence, submitted_at))

    async def _capture_opening_record(self) -> OpeningInputRecord | None:
        session_id = self._session_id or self._resume_candidate
        if not session_id or self._answering:
            return None
        return await asyncio.to_thread(
            OpeningInputRecord.capture,
            self._environ,
            self.config.cwd,
            session_id,
        )

    def _awaiting_opening_record(self, session_id: str, key: str, sequence: int) -> bool:
        return (
            self._reader is not None
            and not self._reader.done()
            and self._session_id in (None, session_id)
            and self._turn_seq == sequence
            and self._open is None
            and not self._closed
            and not self._answering
            and self._ledger.phase(key) is InputPhase.RECEIVED
        )

    async def _observe_opening_record(
        self, record: OpeningInputRecord, key: str, sequence: int, submitted_at: float
    ) -> None:
        still_waiting = partial(self._awaiting_opening_record, record.session_id, key, sequence)
        if await record.wait_for(
            key_uuid(key),
            self._clock,
            still_waiting,
            session_bound=lambda: self._session_id == record.session_id,
            agent_id=self.agent_id,
            submitted_at=submitted_at,
        ):
            self._accept_input(key)

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        if not self._open_turn_named(turn_id):
            return unobserved_cancel(turn_id=turn_id)
        transport = self._require_transport()
        pid = self._cli_pid
        turn_id = self._open_id()
        observed = tool_snapshot(self._probe, pid)
        spawned = foreground_work(observed, self._baseline, self._claimed_by_background)
        started = self._monotonic()
        await self._interrupt_control(transport)
        interrupt_ms = (self._monotonic() - started) * 1000.0
        if pid is None:
            return unobserved_cancel(turn_id=turn_id, interrupt_ms=interrupt_ms)
        gone, waited_ms = await wait_gone(
            self._probe,
            spawned,
            timeout_seconds=self.config.cancel_settle_seconds,
            poll_seconds=CANCEL_POLL_SECONDS,
            clock=self._clock,
        )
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
        )

    async def compact(self) -> None:
        if self._closed:
            raise SessionClosedError("session is closed")
        if self._auth_invalidated:
            raise SessionClosedError("Claude session authentication failed; start a new session")
        if (
            self._open is not None
            or self._ledger.keys_in(InputPhase.SENT)
            or self._ledger.keys_in(InputPhase.RECEIVED)
            or self._answering
        ):
            raise CompactWhileRunningError("Claude cannot compact while a turn is running")
        if self._compact is not None:
            raise HarnessCompactError("Claude compaction is already in progress")
        transport = self._require_transport()
        pending = PendingCompact()
        self._compact = pending
        try:
            try:
                await transport.write(compact_message())
            except Exception as exc:
                raise HarnessCompactError(f"Claude compact request failed: {exc}") from exc
            await wait_compact_completion(
                pending.completion,
                missing="Claude compaction finished without a compact_boundary",
                grace_seconds=self.config.compact_boundary_seconds,
            )
        finally:
            if self._compact is pending:
                self._compact = None

    async def _interrupt_control(self, transport: ClaudeTransportProtocol) -> None:
        errors: list[Exception] = []

        async def send() -> None:
            try:
                _ = await transport.request("interrupt")
            except Exception as exc:
                errors.append(exc)

        await asyncio.shield(self._spawn(send()))
        if errors:
            raise errors[0]

    def _build_transport(self, resume: str | None) -> ClaudeTransportProtocol:
        environment = closed_cli_environment(self.harness, recipe=self._environ)
        child_env = build_child_env(environment, cwd=self.config.cwd)
        if self._transport_factory is not None:
            cli_path = self.config.cli_path or "claude"
            argv = build_cli_args(self.config, cli_path=cli_path, resume=resume)
            return self._transport_factory(
                argv,
                cwd=self.config.cwd,
                environ=child_env,
                max_buffer_size=self.config.max_buffer_size,
                oom_score_adj=self.config.oom_score_adj,
            )
        if self.config.cli_path is None:
            raise ValueError("BridgeConfig.cli_path must be set to spawn the Claude CLI")
        argv = build_cli_args(self.config, cli_path=self.config.cli_path, resume=resume)
        return ClaudeSubprocessTransport(
            argv,
            cwd=self.config.cwd,
            environ=child_env,
            max_buffer_size=self.config.max_buffer_size,
            oom_score_adj=self.config.oom_score_adj,
        )

    async def _read_loop(self) -> None:
        transport = self._require_transport()
        try:
            async for message in transport.messages():
                await self._handle(message)
                # A partial frame only adds text. One that opens a turn says so through `_emit`.
                if message.get("type") != "stream_event":
                    self.on_change()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = transport.returncode
            reason = StreamEndReason.PROCESS_ERROR if code else StreamEndReason.PROTOCOL_ERROR
            tail = transport.stderr_tail
            detail = f" (stderr: {tail})" if tail else ""
            if self._compact is not None:
                self._compact.fail(f"Claude CLI exited during compaction: {exc}")
            self._emit(
                SessionFailed(
                    f"session stream failed: {exc}{detail}",
                    StreamEnd(reason, generation=self.generation, exit_code=code),
                )
            )
        else:
            code = transport.returncode
            tail = transport.stderr_tail
            detail = f": {tail}" if tail else ""
            if self._compact is not None:
                self._compact.fail(f"Claude stream ended during compaction (exit {code})")
            self._emit(
                SessionFailed(
                    f"Claude event stream ended (exit code: {code}){detail}",
                    StreamEnd(eof_reason(code), generation=self.generation, exit_code=code),
                )
            )

    async def _handle(self, message: dict[str, object]) -> None:
        kind = message_kind(message)
        match kind:
            case MessageKind.RESULT:
                self._handle_result(message)
            case MessageKind.TASK_NOTIFICATION:
                self._handle_task_notification(message)
            case MessageKind.TASK_STARTED:
                self._track_task_started(message)
            case MessageKind.TASK_UPDATED:
                self._track_task_update(message)
            case MessageKind.SESSION:
                await self._handle_session_message(message)
            case MessageKind.TURN:
                self._handle_turn_message(message)
            case _:
                assert_never(kind)

    async def _handle_session_message(self, message: dict[str, object]) -> None:
        for event in map_message(message, turn_id=None):
            if isinstance(event, ContextCompacted):
                self._emit(replace(event, turn_id=self._open_id()))
                if self._compact is not None:
                    self._compact.completion.mark_compacted()
                continue
            if isinstance(event, SessionStarted):
                identity = started_identity(event, session_id=self._session_id, model=self._model)
                self._session_id = identity.session_id
                self._model = identity.model
                self._warn_unmounted(message)
                self._emit(event)
                await self._bind()
                continue
            if isinstance(event, RateLimitObserved):
                self._emit(replace(event, account_key=self._subscription_account_key))
            else:
                self._emit(event)

    # The CLI sends an init at the start of every turn, so a server is named again only when its
    # status changes.
    def _warn_unmounted(self, init: Mapping[str, object]) -> None:
        unmounted = unmounted_servers(init, [server.name for server in self.config.mcp_servers])
        for name, status in unmounted:
            if (name, status) not in self._unmounted:
                logger.warning(
                    "Claude CLI did not mount the configured MCP server {}: {}",
                    name,
                    status,
                    event="claude_mcp_server_unmounted",
                    server=name,
                    status=status,
                    session_id=self._session_id,
                )
        self._unmounted = unmounted

    def _handle_turn_message(self, message: dict[str, object]) -> None:
        if is_subagent_message(message):
            return
        if message.get("type") == "user" and not is_tool_result(message):
            self._handle_echo(message)
            return
        assistant_error = parse_assistant_error(message)
        turn = self._open or self._open_harness_turn(None)
        mapped = map_message(message, turn_id=turn.turn_id, streamed=self._streamed)
        self._open = turn.with_parts(
            assistant_texts(mapped),
            stepped=counts_as_step(message, mapped),
            errors=(assistant_error,) if assistant_error is not None else (),
        )
        for event in mapped:
            self._emit(event)
        if (
            usage := self._context.usage_event(
                message, turn_id=turn.turn_id, generation=self.generation
            )
        ) is not None:
            self._emit(usage)
        self._track_scheduling(message, mapped)

    def _handle_echo(self, message: dict[str, object]) -> None:
        key = self._uuid_keys.get(str(message.get("uuid") or ""))
        if key is None:
            origin = origin_kind(message)
            if self._open is None and origin not in (None, "human"):
                _ = self._open_harness_turn(origin)
            return
        self._accept_input(key)

    def _accept_input(self, key: str) -> None:
        if self._ledger.phase(key) is InputPhase.IN_CONTEXT:
            return
        self._echo_seen = True
        if self._open is None:
            self._open_input_turn(key)
        else:
            self._absorb(key)
        if self._open is not None:
            self._apply(self._ledger.in_context(key, self._open.turn_id))

    def _absorb(self, key: str) -> None:
        turn = self._open
        if turn is not None:
            self._open = turn.absorbing(key)

    def _open_input_turn(self, key: str) -> None:
        self._invalidate_compact("Claude input turn opened during compaction")
        turn_id = self._mint_turn_id()
        self._baseline = tool_snapshot(self._probe, self._cli_pid)
        self._open = OpenTurn(turn_id, (key,))
        revived = self._ledger.scope_of(key) is not None
        self._emit(
            TurnStarted(
                turn_id,
                TurnOrigin.HARNESS if revived else TurnOrigin.INPUT,
                (key,),
                self.generation,
                cause=HarnessCause.QUEUED_INPUT_REVIVED if revived else None,
            )
        )

    def _open_harness_turn(self, origin: str | None) -> OpenTurn:
        turn_id = self._mint_turn_id()
        cause = harness_cause(origin)
        if origin in (None, "task-notification") and self._answering:
            self._answering = self._answering[1:]
            cause = HarnessCause.BACKGROUND_TASK
        self._baseline = tool_snapshot(self._probe, self._cli_pid)
        if cause is HarnessCause.UNKNOWN:
            self._scheduled, fired = self._scheduled.fired(self._clock.now().timestamp())
            if fired:
                cause = HarnessCause.SCHEDULED_WAKE
        self._open = OpenTurn(turn_id)
        self._observed.add(turn_id)
        self._emit(
            TurnStarted(
                turn_id, TurnOrigin.HARNESS, (), self.generation, cause=cause, detail=origin
            )
        )
        return self._open

    def _open_id(self) -> str | None:
        return self._open.turn_id if self._open is not None else None

    def _open_turn_named(self, turn_id: str | None) -> bool:
        turn = self._open
        return turn is not None and (turn_id is None or turn_id == turn.turn_id)

    def _handle_task_notification(self, message: dict[str, object]) -> None:
        self._background = self._background.reported(task_id(message))
        events = map_message(message, turn_id=None)
        for event in events:
            self._emit(event)
        report = next((event for event in events if isinstance(event, UnsolicitedOutput)), None)
        if self._open is None and report is not None and message.get("status") != "stopped":
            self._expect_answer(task_id(message), report.text)

    def _expect_answer(self, task_id: str, report: str) -> None:
        deadline = self._clock.now().timestamp() + ANSWER_WAIT_SECONDS
        summary = report.splitlines()[1:2] or [f"task {task_id}"]
        item = BackgroundItem(
            BackgroundKind.TURN, describe(f"the CLI did not answer yet: {summary[0]}")
        )
        awaited = AwaitedAnswer(item, deadline)
        self._answering = (*self._answering, awaited)
        _ = self._spawn(self._lapse_answer(awaited))

    async def _lapse_answer(self, awaited: AwaitedAnswer) -> None:
        await self._clock.asleep(ANSWER_WAIT_SECONDS)
        if self._closed or not any(entry is awaited for entry in self._answering):
            return
        self._answering = tuple(entry for entry in self._answering if entry is not awaited)
        self.on_change()

    def _track_task_started(self, message: dict[str, object]) -> None:
        claimed = self._claimed_by_background | frozenset(tool_snapshot(self._probe, self._cli_pid))
        self._claimed_by_background = frozenset(pid for pid in claimed if self._probe.is_alive(pid))
        self._background = self._background.started(
            task_id(message),
            description=str(message.get("description") or ""),
            task_type=str(message.get("task_type") or ""),
            started_at=self._clock.now().timestamp(),
        )

    def _track_task_update(self, message: dict[str, object]) -> None:
        self._background = self._background.updated(task_id(message), task_update_status(message))

    def _track_scheduling(self, message: dict[str, object], mapped: Sequence[object]) -> None:
        structured = message.get("tool_use_result")
        now = self._clock.now().timestamp()
        for event in mapped:
            if isinstance(event, ToolUse):
                self._scheduled = self._scheduled.tool_used(
                    event.tool_use_id, event.name, event.tool_input
                )
            elif isinstance(event, ToolResult):
                self._scheduled = self._scheduled.tool_returned(
                    event.tool_use_id,
                    content=event.content,
                    is_error=event.is_error,
                    structured=structured if is_object_dict(structured) else None,
                    now=now,
                    # The CLI refuses a date that never comes, and computing that one raises.
                    fire_fallback=(
                        None if event.is_error else self._one_shot_fire(event.tool_use_id)
                    ),
                )

    def _one_shot_fire(self, tool_use_id: str) -> float | None:
        fields = self._scheduled.call_input(tool_use_id, "CronCreate")
        cron = None if fields is None else fields.get("cron")
        zone = self.config.cron_timezone
        if (
            zone is None
            or fields is None
            or fields.get("recurring", True) is not False
            or not isinstance(cron, str)
        ):
            return None
        return cron_fire_after(cron, self._clock.now().timestamp(), zone)

    def _next_fire(self, cron: str, after: float) -> float | None:
        zone = self.config.cron_timezone
        return None if zone is None else cron_fire_after(cron, after, zone)

    def background_work(self) -> BackgroundWork:
        if self._closed:
            return BackgroundWork()
        now = self._clock.now().timestamp()
        return BackgroundWork(
            (
                *self._background.items,
                *self._scheduled.reported_at(
                    now, self._next_fire, timezone=cron_zone_name(self.config.cron_timezone)
                ),
                *(a.item for a in self._answering if now < a.deadline),
                *self._observed_turn_items(),
            )
        )

    def _handle_result(self, message: dict[str, object]) -> None:
        fields = parse_result(message)
        if self._compact is not None and self._is_compact_result(fields):
            self._compact.result(message)
            self._cli_cost = fields.total_cost_usd
            return
        if (
            self._compact is not None
            and self._open is None
            and (self._ledger.keys_in(InputPhase.SENT) or self._ledger.keys_in(InputPhase.RECEIVED))
        ):
            self._invalidate_compact("Claude input turn opened during compaction")
        if (
            fields.origin_kind in (None, "", "human")
            and not self._echo_seen
            and self._ledger.keys_in(InputPhase.RECEIVED)
        ):
            error = "the CLI did not echo our user message; replay-user-messages is not available"
            self._emit(SessionFailed(error=error))
            return
        turn = self._open or self._open_harness_turn(fields.origin_kind)
        if (
            update := self._context.note_result(
                message,
                model=self._model,
                last=self.context_usage(),
                turn_id=turn.turn_id,
                generation=self.generation,
            )
        ) is not None:
            self._emit(update)
        settlement = settle_result(
            fields,
            turn=RunningTurn(
                turn_id=turn.turn_id,
                parts=turn.parts,
                steps=turn.steps,
                assistant_errors=turn.assistant_errors,
            ),
            session_id=self._session_id,
            totals=self._totals,
            cost_before=self._cli_cost,
        )
        self._cli_cost = fields.total_cost_usd
        self._totals = settlement.totals
        self._session_id = settlement.session_id
        completed = replace(settlement.completed, generation=self.generation)
        self._open = None
        if session_recycle_reason(completed) is not None:
            self._auth_invalidated = True
        self._emit(completed)
        if completed.interrupted:
            self._emit(InterruptConfirmed(turn.turn_id, self.generation))
        self._observed.discard(turn.turn_id)

    def _is_compact_result(self, fields: ResultFields) -> bool:
        if self._open is not None:
            return False
        if self._ledger.keys_in(InputPhase.SENT) or self._ledger.keys_in(InputPhase.RECEIVED):
            return False
        return fields.origin_kind in (None, "", "human")

    def _invalidate_compact(self, message: str) -> None:
        pending, self._compact = self._compact, None
        if pending is not None:
            pending.fail(message)

    def _require_transport(self) -> ClaudeTransportProtocol:
        if self._transport is None:
            raise SessionClosedError("session is not started")
        return self._transport


async def _initialize(
    transport: ClaudeTransportProtocol, resume: str | None
) -> Mapping[str, object]:
    try:
        return await transport.request("initialize", {"hooks": None})
    except TransportClosedError as error:
        if resume is None or f"No conversation found with session ID: {resume}" not in str(error):
            raise
        raise HarnessConfigurationError(
            f"claude cannot resume the conversation: {error}"
        ) from error


async def _close_quietly(transport: ClaudeTransportProtocol) -> None:
    try:
        await transport.close()
    except Exception:
        logger.opt(exception=True).warning("Claude transport cleanup failed after startup error")


async def _ask_stops(transport: ClaudeTransportProtocol, task_ids: list[str]) -> None:
    _ = await asyncio.gather(
        *(transport.request("stop_task", {"task_id": task_id}) for task_id in task_ids),
        return_exceptions=True,
    )


__all__ = [
    "CANCEL_POLL_SECONDS",
    "EVENT_STREAM_END",
    "CancelReport",
    "ClaudeSession",
    "SessionClosedError",
]
