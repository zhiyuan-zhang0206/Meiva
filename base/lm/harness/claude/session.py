from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from functools import partial
from types import MappingProxyType
from typing import assert_never, override

import claude_agent_sdk
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from croniter import croniter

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
from base.host.boundary.json_values import is_object_dict
from base.host.env.lifecycle import StopOutcome, observe_process_tree, stop_process
from base.host.env.process_lifecycle import ProcessKind, StopRequest, stop_plan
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
    ClaudeClientProtocol,
    ClaudeSdkProtocol,
    initialized_subscription_account,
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
from base.lm.harness.claude.inbound import (
    AwaitedAnswer,
    BackgroundTasks,
    MessageKind,
    ScheduledWork,
    assistant_texts,
    counts_as_step,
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
from base.lm.harness.claude.options import option_values
from base.lm.harness.claude.settle import PendingCompact, RunningTurn, settle_result
from base.lm.harness.claude.transcript.window import OpeningInputRecord
from base.lm.harness.delivery import HarnessInput, InputPhase, validated_batch
from base.lm.harness.faults import session_recycle_reason
from base.lm.harness.process import (
    ChildProbe,
    apply_process_oom_score_adj,
    client_pid,
    client_process,
    process_returncode,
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
)
from base.log import logger


async def _one_message(message: dict[str, object]) -> AsyncIterator[dict[str, object]]:
    yield message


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


class _HostClaudeTransport(SubprocessCLITransport):
    @override
    async def _check_claude_version(self) -> None:
        # The SDK's diagnostic-only version probe spawns with the unfiltered process environment.
        return

    @override
    async def close(self) -> None:
        process = self._process
        if process is None:
            await super().close()
            return
        members = await asyncio.to_thread(observe_process_tree, process.pid)
        try:
            await super().close()
        finally:
            plan = replace(
                stop_plan(ProcessKind.EXTERNAL_CLI, harness="claude_code"), request=StopRequest.NONE
            )
            result = await asyncio.to_thread(
                stop_process,
                process.pid,
                plan=plan,
                observed=members,
            )
            if result.outcome is StopOutcome.SURVIVED:
                raise RuntimeError(f"Claude process tree did not stop: {result.survivors}")


class ClaudeSession(BaseHarnessSession[BridgeConfig]):
    harness = "claude_code"

    def __init__(
        self,
        config: BridgeConfig,
        *,
        environ: Mapping[str, str],
        parent_environ: Mapping[str, str] = MappingProxyType({}),
        binding: SessionBinding,
        sdk: ClaudeSdkProtocol | None = None,
        probe: ChildProbe | None = None,
        clock: SessionClock,
    ) -> None:
        super().__init__(config, binding=binding, probe=probe, clock=clock)
        self._sdk: ClaudeSdkProtocol = sdk if sdk is not None else claude_agent_sdk
        self._environ = dict(environ)
        self._parent_environ = parent_environ
        # meiva:note
        # The SDK resolves a bare `claude` with `shutil.which` against this process's own
        # PATH, and the bridge child this session runs in is handed an environment with
        # none. Pin the CLI we resolved; an injected SDK is a test double and must
        # not require the binary to exist.
        # meiva:link base/lm/harness/docs/harness.md
        self._cli_path: str | None = None if sdk is not None else config.cli_path
        self._client: ClaudeClientProtocol | None = None
        self._subscription_account_key: str | None = None
        self._resume_candidate: str | None = None
        self._cli_pid: int | None = None
        # meiva:note
        # The tasks the CLI says are running: started and not yet reported terminal.
        # `close()` is their one stop caller, and the note there says why.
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

    async def start(self, *, resume: str | None = None) -> None:
        if self._client is not None:
            raise RuntimeError("session already started")
        if self._closed:
            raise SessionClosedError("session is closed")
        resume = await self._resolve_resume(resume)
        _ = self._begin_generation()
        self._resume_candidate = resume
        client = self._build_client(resume)
        try:
            await client.connect()
            info = await client.get_server_info()
        except claude_agent_sdk.ClaudeSDKError as exc:
            self._client = None
            await _disconnect_quietly(client)
            raise RuntimeError(str(exc)) from exc
        self._client = client
        self._subscription_account_key = initialized_subscription_account(info)
        self._cli_pid = client_pid(client)
        _ = apply_process_oom_score_adj(self._cli_pid, self.config.oom_score_adj, probe=self._probe)
        await self._enter_tasks()
        self._reader = self._spawn(self._read_loop())

    async def close(self, *, reason: str = "closed") -> None:
        if self._closed:
            return
        self._closed = True
        # Background work lives across interrupts. Ask the CLI to stop it on close
        # while its reader can still receive the control replies.
        client, live = self._client, list(self._background.open_task_ids)
        self._background = BackgroundTasks()
        self._scheduled = ScheduledWork()
        self._open = None
        if self._compact is not None:
            self._compact.fail("Claude session closed during compaction")
        try:
            if client is not None and live:
                plan = stop_plan(ProcessKind.EXTERNAL_CLI, harness="claude_code")
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(plan.request_grace_s):
                        await self._stop_while_read(client, live)
            await self._close_tasks()
            if client is not None:
                child = client_process(client)
                try:
                    await client.disconnect()
                except claude_agent_sdk.ClaudeSDKError as exc:
                    raise RuntimeError(str(exc)) from exc
                self._exit_code = process_returncode(child)
        finally:
            self._finish_close(reason)

    # meiva:note
    # The CLI answers a stop on the stream the reader drains, so once the reader has ended (the
    # SDK's own read failed, or the CLI's stdout closed) no answer can arrive: the SDK would wait
    # out its control-request timeout, about a minute, while the CLI keeps running a turn whose
    # registration the bridge has already retired. The stops therefore race the
    # reader, and a reader that has ended, or ends first, sends the close straight on to
    # `disconnect()`; whatever the stops did not end is then the residue check's to report.
    # meiva:link base/lm/harness/claude/docs/background-tasks.md
    async def _stop_while_read(self, client: ClaudeClientProtocol, task_ids: list[str]) -> None:
        reader = self._reader
        if reader is None or reader.done():
            return
        async with asyncio.TaskGroup() as group:
            stops = group.create_task(_ask_stops(client, task_ids))
            _ = await asyncio.wait({stops, reader}, return_when=asyncio.FIRST_COMPLETED)
            if not stops.done():
                _ = stops.cancel()

    @property
    def cli_pid(self) -> int | None:
        return self._cli_pid

    # meiva:note
    # A write earns only a weak receipt. The CLI can absorb it at the next tool boundary
    # or revive it in its own turn, including after an interrupt.
    # meiva:link base/lm/harness/docs/delivery.md
    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        for entry in validated_batch(inputs):
            await self._send(entry)

    async def steer(self, command: SteerCommand) -> bool:
        if accepted := (self._open_id(), self.generation) == (command.turn_id, command.generation):
            await self._send(command.input)
        return accepted

    # meiva:note
    # A write behind an unsettled input or an open turn can be absorbed or revived.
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
        client = self._require_client()
        scope = self._send_scope()
        self._ledger = self._ledger.sent(entry.key, scope=scope)
        wire_id = key_uuid(entry.key)
        self._uuid_keys[wire_id] = entry.key
        try:
            await client.query(_one_message(user_message(entry)))
        except claude_agent_sdk.ClaudeSDKError as exc:
            self._apply(self._ledger.lost(entry.key))
            raise RuntimeError(str(exc)) from exc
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

    # meiva:note
    # The CLI interrupts its own foreground commands. The adapter waits for those tool processes,
    # excluding helpers and tools attributed to background tasks, before reporting settlement.
    # meiva:link base/lm/harness/docs/harness.md
    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        if not self._open_turn_named(turn_id):
            return unobserved_cancel(turn_id=turn_id)
        client = self._require_client()
        pid = self._cli_pid
        turn_id = self._open_id()
        observed = tool_snapshot(self._probe, pid)
        spawned = foreground_work(observed, self._baseline, self._claimed_by_background)
        started = self._monotonic()
        await self._interrupt_control(client)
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

    # meiva:note
    # Ask the CLI to compact through its stream-json input; waits for its result plus `ContextCompacted`.
    # meiva:link base/lm/harness/claude/docs/claude.md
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
        client = self._require_client()
        pending = PendingCompact()
        self._compact = pending
        try:
            try:
                await client.query(_one_message(compact_message()))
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

    # meiva:note
    # The result may reach the bridge before the SDK sees its control reply.
    # Let the session finish that exchange so the SDK can clear its request
    # bookkeeping even when the foreground no longer needs to await the ACK.
    async def _interrupt_control(self, client: ClaudeClientProtocol) -> None:
        errors: list[Exception] = []

        async def send() -> None:
            try:
                await client.interrupt()
            except Exception as exc:
                errors.append(exc)

        await asyncio.shield(self._spawn(send()))
        if errors:
            error = errors[0]
            if isinstance(error, claude_agent_sdk.ClaudeSDKError):
                raise RuntimeError(str(error)) from error
            raise error

    def _build_client(self, resume: str | None) -> ClaudeClientProtocol:
        options = self._sdk.ClaudeAgentOptions
        environment = closed_cli_environment(
            self.harness, parent=self._parent_environ, recipe=self._environ
        )
        values = option_values(
            self.config,
            environ=environment,
            cli_path=self._cli_path,
            option_fields=getattr(options, "__dataclass_fields__", {}),
            resume=resume,
        )
        if self._sdk is not claude_agent_sdk:
            return self._sdk.ClaudeSDKClient(options=options(**values))

        sdk_options = options(**values)
        if not isinstance(sdk_options, claude_agent_sdk.ClaudeAgentOptions):
            raise TypeError("Claude SDK returned invalid session options")
        # The SDK supplies these defaults only when its merged environment has no override.
        sdk_options.env["CLAUDE_CODE_ENTRYPOINT"] = "sdk-py"
        sdk_options.env["CLAUDE_CODE_SDK_READS_SESSION_STATE"] = "1"
        transport = _HostClaudeTransport(prompt=_one_message({}), options=sdk_options)
        return claude_agent_sdk.ClaudeSDKClient(options=sdk_options, transport=transport)

    async def _read_loop(self) -> None:
        client = self._require_client()
        try:
            async for message in client.receive_messages():
                await self._handle(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = process_returncode(client_process(client))
            reason = StreamEndReason.PROCESS_ERROR if code else StreamEndReason.PROTOCOL_ERROR
            if self._compact is not None:
                self._compact.fail(f"Claude CLI exited during compaction: {exc}")
            self._emit(
                SessionFailed(
                    f"session stream failed: {exc}",
                    StreamEnd(reason, generation=self.generation, exit_code=code),
                )
            )
        else:
            code = process_returncode(client_process(client))
            if self._compact is not None:
                self._compact.fail(f"Claude stream ended during compaction (exit {code})")
            self._emit(
                SessionFailed(
                    f"Claude event stream ended (exit code: {code})",
                    StreamEnd(eof_reason(code), generation=self.generation, exit_code=code),
                )
            )

    # meiva:note
    # One dispatch table, keyed by the provider's own class name: a result is a turn
    # boundary, the task messages are reports about work outside the turn, the session
    # messages are about the session, and everything else is inside the running turn.
    # meiva:link base/lm/harness/claude/docs/background-tasks.md
    async def _handle(self, message: object) -> None:
        kind = message_kind(type(message).__name__)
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

    async def _handle_session_message(self, message: object) -> None:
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
                self._emit(event)
                await self._bind()
                continue
            if isinstance(event, RateLimitObserved):
                self._emit(replace(event, account_key=self._subscription_account_key))
            else:
                self._emit(event)

    # meiva:note
    # Parent content belongs to the turn the echoes and results say is open. A user
    # message is either a tool result (content of the open turn) or an echo of an input: an echo of
    # one of our uuids opens a turn or joins the open one, an echo that is not ours is ignored unless
    # it names why the CLI began a turn. Content with no turn open means the CLI began one itself.
    # meiva:link base/lm/harness/docs/delivery.md
    def _handle_turn_message(self, message: object) -> None:
        if is_subagent_message(message):
            return
        if type(message).__name__ == "UserMessage" and not is_tool_result(message):
            self._handle_echo(message)
            return
        assistant_error = parse_assistant_error(message)
        turn = self._open or self._open_harness_turn(None)
        mapped = map_message(message, turn_id=turn.turn_id, streamed=self._streamed)
        self._open = turn.with_parts(
            assistant_texts(mapped),
            stepped=counts_as_step(type(message).__name__, mapped),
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

    def _handle_echo(self, message: object) -> None:
        key = self._uuid_keys.get(str(getattr(message, "uuid", "") or ""))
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

    # meiva:note
    # An echo of our input with no turn open begins a turn. If it was written while another turn ran and
    # that turn ended without taking it, the CLI revived it as a turn of its own: that is a harness turn
    # (QUEUED_INPUT_REVIVED) that names the key. Otherwise the input started the turn.
    # meiva:link base/lm/harness/docs/delivery.md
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

    def _handle_task_notification(self, message: object) -> None:
        self._background = self._background.reported(task_id(message))
        # meiva:note
        # An idle notification is recorded in the event stream, never delivered while the CLI can still
        # answer it: the CLI reads it itself in a turn of its own (recorded for a finished, a failed
        # and a monitored task). The session counts as busy until that turn opens, for at most
        # `ANSWER_WAIT_SECONDS`.
        # meiva:link base/lm/harness/claude/docs/background-tasks.md
        events = map_message(message, turn_id=None)
        for event in events:
            self._emit(event)
        report = next((event for event in events if isinstance(event, UnsolicitedOutput)), None)
        if (
            self._open is None
            and report is not None
            and getattr(message, "status", None) != "stopped"
        ):
            self._expect_answer(task_id(message), report.text)

    # meiva:note
    # Between a task notification that reaches an idle session and the first frame of the CLI's own
    # turn over it there is a model call (about 15 s with the nudge the CLI may add, recorded in
    # fixtures/background_bash.json). The task is no longer open and no observed turn exists yet, so
    # without this the session would report no work and could be recycled by the idle TTL (a command
    # that ran longer than it) before the CLI answered, losing the report. Each idle notification is
    # kept with its report; the next turn the CLI opens with no origin or the `task-notification`
    # one answers the oldest (a turn of ours or a timer's does not), and the observed-turn item takes
    # over. After `ANSWER_WAIT_SECONDS` with no such turn the item is dropped, so a CLI that does not
    # answer cannot keep the session forever; the report stays in the event stream only and is not
    # handed to the agent. A notification for a task that was stopped while the session was idle is
    # not waited for at all: the CLI sent no turn for it and carried it into the next input's context
    # (`stop_idle_*` in fixtures/background_ends.json), so delivering it would only repeat it and
    # wake the agent for a task that was stopped on purpose.
    # meiva:link base/lm/harness/claude/docs/background-tasks.md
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

    def _track_task_started(self, message: object) -> None:
        claimed = self._claimed_by_background | frozenset(tool_snapshot(self._probe, self._cli_pid))
        self._claimed_by_background = frozenset(pid for pid in claimed if self._probe.is_alive(pid))
        self._background = self._background.started(
            task_id(message),
            description=str(getattr(message, "description", "") or ""),
            task_type=str(getattr(message, "task_type", "") or ""),
            started_at=self._clock.now().timestamp(),
        )

    def _track_task_update(self, message: object) -> None:
        self._background = self._background.updated(task_id(message), task_update_status(message))

    # meiva:note
    # Follow the model's own timer tools through the stream: a call is remembered when the model makes
    # it and applied when its result arrives, with the structured result the SDK attaches to the
    # user message when it has one.
    # meiva:link base/lm/harness/claude/docs/background-tasks.md
    def _track_scheduling(self, message: object, mapped: Sequence[object]) -> None:
        structured: object = getattr(message, "tool_use_result", None)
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
                    fire_fallback=self._one_shot_fire(event.tool_use_id),
                )

    # meiva:note
    # The structured result is not always in the stream (a fired one-shot cron was recorded with none),
    # so a one-shot job's due time falls back to the next match of its own five-field expression, which
    # the CLI process reads in its own zone (`cron_timezone`, handed down by the launcher). An expression croniter cannot read yields None and the job keeps the
    # seven-day bound rather than a guess.
    # meiva:link base/lm/harness/claude/docs/background-tasks.md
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
        try:
            start = datetime.fromtimestamp(self._clock.now().timestamp(), tz=zone)
            return croniter(cron, start).get_next(datetime).timestamp()
        except (ValueError, KeyError):
            return None

    def background_work(self) -> BackgroundWork:
        if self._closed:
            return BackgroundWork()
        now = self._clock.now().timestamp()
        return BackgroundWork(
            (
                *self._background.items,
                *self._scheduled.pending_at(now),
                *(a.item for a in self._answering if now < a.deadline),
                *self._observed_turn_items(),
            )
        )

    # meiva:note
    # A result ends the open turn, whoever began it: a turn of ours settles its ticket, a turn the CLI
    # began (a background-task answer, a revived input, a timer) completes as an observed turn and the
    # next queued submission goes after it. A result with no turn open still completes a turn: the
    # CLI ran one that produced no content. On resume, a stopped background task can emit such a
    # result before the first input's echo. Only an unlabelled or human result can show that the
    # first input ran without its required echo.
    # meiva:link base/lm/harness/docs/delivery.md
    def _handle_result(self, message: object) -> None:
        fields = parse_result(message)
        if self._compact is not None and self._is_compact_result(fields):
            self._compact.result(message)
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
        )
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

    # meiva:note
    # Only a result with no running turn, no unsettled input and a human or unlabelled origin belongs
    # to the pending slash command; a resumed background result or an input turn keeps its own path.
    # meiva:link base/lm/harness/claude/docs/claude.md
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

    def _require_client(self) -> ClaudeClientProtocol:
        if self._client is None:
            raise SessionClosedError("session is not started")
        return self._client


async def _disconnect_quietly(client: ClaudeClientProtocol) -> None:
    try:
        await client.disconnect()
    except Exception:
        logger.opt(exception=True).warning("Claude client cleanup failed after startup error")


# meiva:note
# A stop that fails is not the close's failure (see `close`), so each answer, error or not, is
# collected and the residue check that follows reports whatever kept running.
async def _ask_stops(client: ClaudeClientProtocol, task_ids: list[str]) -> None:
    _ = await asyncio.gather(
        *(client.stop_task(task_id) for task_id in task_ids), return_exceptions=True
    )


__all__ = [
    "CANCEL_POLL_SECONDS",
    "EVENT_STREAM_END",
    "CancelReport",
    "ClaudeSession",
    "SessionClosedError",
]
