from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from typing import Literal

from base.api_contracts.status import HostTurnFailureCause
from base.lm.harness import (
    BridgeEvent,
    HarnessInput,
    InputInContext,
    InputLost,
    InputRejected,
    ProviderRecordProjection,
    RateLimitObserved,
    SessionFailed,
    SessionStarted,
    TurnCompleted,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.antigravity import AgySession
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.transcript.output_evidence import ClaudeRecordFloor
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.faults import fault_is_quota_exhaustion, session_recycle_reason

from .agy_record import AgyTerminalReason
from .codex_record import CodexRecordFloor
from .reply_stream import ProviderReplyDrafts
from .work_steps import ProviderWorkSteps

type _Session = ClaudeSession | CodexSession | AgySession
type HostHarnessStatus = Literal[
    "completed", "unsealed_stop", "not_submitted", "auth_failed", "interrupted", "unknown"
]
type ClaudeRateLimitObserver = Callable[[RateLimitObserved], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class HostHarnessOutcome:
    status: HostHarnessStatus
    session_id: str | None
    detail: str | None = None
    provider_turn_id: str | None = None
    record_floor: ClaudeRecordFloor | None = None
    codex_floor: CodexRecordFloor | None = None
    agy_projection: ProviderRecordProjection | None = None
    agy_stop_reason: AgyTerminalReason | None = None
    input_keys: tuple[str, ...] = ()
    following: tuple[HostHarnessOutcome, ...] = ()
    # The Claude CLI joined the input to a turn of its own; `record_floor` is that turn's floor.
    absorbed: bool = False
    # The provider error the turn's own result names (`_error_cause`), for a turn that
    # did not complete.
    error_cause: HostTurnFailureCause | None = None


@dataclass(frozen=True, slots=True)
class ProviderChatSteering:
    wake: asyncio.Event
    prepare: Callable[[], Awaitable[HarnessInput | None]]
    acknowledge: Callable[[str], None]
    reject: Callable[[str], None]


class HostHarnessStreamError(RuntimeError): ...


@dataclass(slots=True)
class ObservedHostTurn:
    turn_id: str | None = None
    in_context: bool = False
    drafts: ProviderReplyDrafts | None = None
    work: ProviderWorkSteps | None = None
    provider_turn_id: str | None = None
    draft_origin: tuple[str, int] | None = None
    draft_input: tuple[str, int] | None = None
    steering: ProviderChatSteering | None = None
    pending: dict[str, None] = field(default_factory=dict[str, None])
    inputs: list[str] = field(default_factory=list[str])
    defer: bool = False
    batch_steering: bool = False

    async def _offer(self, session: _Session, target: tuple[str, int]) -> None:
        if (steering := self.steering) is None:
            return
        steering.wake.clear()
        while True:
            entry = await steering.prepare()
            if entry is None:
                return
            if not await session.steer(entry, *target):
                steering.reject(entry.key)
                self.defer = True
                return
            self.pending[entry.key] = None
            if not self.batch_steering:
                return

    def _observe_steering(self, event: BridgeEvent) -> None:
        steering, pending = self.steering, self.pending
        if steering is None or not pending:
            return
        if isinstance(event, InputInContext) and event.key in pending:
            if event.turn_id != self.turn_id:
                raise HostHarnessStreamError("Steered input was attributed outside its foreground")
            steering.acknowledge(event.key)
            self.inputs.append(event.key)
            del pending[event.key]
            steering.wake.set()
        elif isinstance(event, (InputRejected, InputLost)) and event.key in pending:
            if isinstance(event, InputRejected):
                steering.reject(event.key)
                del pending[event.key]
            self.defer = True

    async def _events(
        self, session: _Session, events: AsyncIterator[BridgeEvent], tasks: asyncio.TaskGroup
    ) -> AsyncGenerator[BridgeEvent]:
        if (steering := self.steering) is None:
            async for event in events:
                yield event
            return

        async def read() -> BridgeEvent | None:
            return await anext(events, None)

        reader = tasks.create_task(read())
        try:
            while True:
                target = self.draft_origin
                if (
                    target is not None
                    and self.turn_id == target[0]
                    and (self.batch_steering or not self.pending)
                    and not self.defer
                    and not reader.done()
                ):
                    wake = tasks.create_task(steering.wake.wait())
                    try:
                        _ = await asyncio.wait({wake, reader}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        _ = wake.cancel()
                        _ = await asyncio.gather(wake, return_exceptions=True)
                    if wake.done() and not wake.cancelled():
                        await self._offer(session, target)
                        if not reader.done():
                            continue
                if (event := await reader) is None:
                    return
                yield event
                reader = tasks.create_task(read())
        finally:
            _ = reader.cancel()
            _ = await asyncio.gather(reader, return_exceptions=True)

    async def wait(
        self,
        session: _Session,
        key: str,
        expected_session: str,
        *,
        events: AsyncIterator[BridgeEvent] | None = None,
        observe_claude_rate_limit: ClaudeRateLimitObserver | None = None,
    ) -> HostHarnessOutcome:
        completed: list[HostHarnessOutcome] = []
        source = session.events() if events is None else events
        self.batch_steering = isinstance(session, (AgySession, ClaudeSession))
        async with (
            asyncio.TaskGroup() as tasks,
            aclosing(self._events(session, source, tasks)) as stream,
        ):
            async for event in stream:
                if getattr(event, "generation", session.generation) != session.generation:
                    continue
                if isinstance(event, TurnCompleted) and event.turn_id == self.turn_id:
                    _ = self._verify_completion(event, expected_session)
                    outcome = host_outcome(
                        event, expected_session, self, agy=isinstance(session, AgySession)
                    )
                    self.inputs.insert(0, key)
                    completed.append(replace(outcome, input_keys=tuple(self.inputs)))
                    if (
                        not self.pending
                        or not isinstance(session, ClaudeSession)
                        or outcome.status != "completed"
                    ):
                        return replace(completed[0], following=tuple(completed[1:]))
                    key = next(iter(self.pending))
                    self.turn_id = self.draft_origin = self.draft_input = None
                    self.in_context = False
                    self.inputs.clear()
                    self.defer = True
                    continue
                await self._activity(event, key, expected_session, observe_claude_rate_limit)
        raise RuntimeError("Provider closed without a matching result")

    async def _activity(
        self,
        event: BridgeEvent,
        key: str,
        expected_session: str,
        observe_claude_rate_limit: ClaudeRateLimitObserver | None,
    ) -> None:
        self._observe(event, key, expected_session)
        if key in self.pending and isinstance(event, InputInContext) and event.key == key:
            if self.steering is not None:
                self.steering.acknowledge(key)
            self.pending.pop(key, None)
        else:
            self._observe_steering(event)
        if (
            observe_claude_rate_limit is not None
            and isinstance(event, RateLimitObserved)
            and event.session_id == expected_session
        ):
            await observe_claude_rate_limit(event)
        if (origin := self.draft_origin) is None:
            return
        if self.drafts is not None and self.turn_id == origin[0]:
            self.drafts.observe(event, origin[0], admitted=self.draft_input == origin)
        if self.work is not None:
            accepted_keys = (key, *self.inputs, *self.pending)
            await self.work.observe(
                event,
                origin,
                admitted=self.draft_input == origin,
                current=self.turn_id == origin[0],
                input_key=key,
                input_keys=accepted_keys,
                reply_proven=self.drafts is not None and self.drafts.proves_reply(event),
            )

    def _observe(self, event: BridgeEvent, key: str, expected_session: str) -> None:
        if isinstance(event, SessionStarted) and event.session_id != expected_session:
            raise RuntimeError("Provider reported an unexpected session")
        if isinstance(event, (SessionFailed, TurnFaulted)):
            raise HostHarnessStreamError("Provider event stream reported a failure")
        if isinstance(event, TurnStarted) and key in event.keys:
            if self.turn_id != event.turn_id:
                self.in_context = False
            self.turn_id, self.provider_turn_id = event.turn_id, event.provider_turn_id
            if self.draft_origin is None and event.origin is TurnOrigin.INPUT:
                self.draft_origin = (event.turn_id, event.generation)
                if self.steering is not None:
                    self.steering.wake.set()
        if isinstance(event, InputInContext) and event.key == key:
            self.turn_id, self.in_context = event.turn_id, True
            self.draft_input = (event.turn_id, event.generation)

    def _verify_completion(self, event: TurnCompleted, expected_session: str) -> TurnCompleted:
        if not self.in_context or event.session_id != expected_session:
            raise RuntimeError("The provider did not attribute the result to the submitted input")
        return event


def host_outcome(
    terminal: TurnCompleted, expected: str, observed: ObservedHostTurn, *, agy: bool
) -> HostHarnessOutcome:
    cause = _error_cause(terminal)
    if agy:
        reason = _agy_stop_reason(terminal)
        if reason is None:
            detail = "Antigravity stop is unconfirmed"
            return HostHarnessOutcome("unknown", expected, detail, error_cause=cause)
        if terminal.record_projection is None:
            return HostHarnessOutcome("unsealed_stop", expected)
        return HostHarnessOutcome(
            "completed", expected, agy_projection=terminal.record_projection, agy_stop_reason=reason
        )
    # Refused before any model step ran: nothing executed, so the turn is safely retryable.
    if (
        terminal.is_error
        and not terminal.interrupted
        and not terminal.steps
        and session_recycle_reason(terminal) is not None
    ):
        detail = "provider authentication failed"
        return HostHarnessOutcome("auth_failed", expected, detail, error_cause=cause)
    if terminal.is_error or terminal.interrupted:
        detail = "provider reported an unsuccessful turn"
        return HostHarnessOutcome("unknown", expected, detail, error_cause=cause)
    return HostHarnessOutcome("completed", expected, provider_turn_id=observed.provider_turn_id)


# meiva:note
# The provider error a failed turn names, for the turn journal's failure cause: `auth` for a
# rejected login and `quota` for an exhausted quota or rate limit, by the harness fault
# recognisers, which read only the fields the provider declares about the failure (its HTTP
# status, error code, error list and stop reason), never the reply. A failed turn they do not
# recognise, and a turn that was interrupted or did not fail, has no cause.
def _error_cause(terminal: TurnCompleted) -> HostTurnFailureCause | None:
    if not terminal.is_error or terminal.interrupted:
        return None
    if session_recycle_reason(terminal) is not None:
        return HostTurnFailureCause.AUTH
    if fault_is_quota_exhaustion(outcome=terminal):
        return HostTurnFailureCause.QUOTA
    return None


def _agy_stop_reason(terminal: TurnCompleted) -> AgyTerminalReason | None:
    if terminal.interrupted:
        return None
    match terminal.stop_reason:
        case "end_turn" if terminal.permission_denials:
            return "permission_denied"
        case "end_turn" if not terminal.is_error:
            return "end_turn"
        case "refusal" | "max_tokens" | "max_turn_requests" as reason:
            return reason
        case _:
            return None
