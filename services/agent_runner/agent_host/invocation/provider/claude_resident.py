from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from base.lm.harness import (
    BridgeEvent,
    HarnessInput,
    SessionFailed,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    UnsolicitedOutput,
)
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.transcript.output_evidence import (
    LocatorMiss,
    capture_claude_record_floor,
)
from base.lm.harness.session import BackgroundItem
from base.log import logger

from .foreground import (
    ClaudeRateLimitObserver,
    HostHarnessOutcome,
    ObservedHostTurn,
    ProviderChatSteering,
)
from .host_turn import HostToolLaunch, interrupt_provider_turn, queued_events
from .reply_stream import ProviderReplyDrafts
from .work_steps import ProviderWorkSteps

# meiva:link base/lm/harness/docs/owner-turn.md

RESIDENT_UNAVAILABLE = "Claude resident session is unavailable"
_IDLE_POLL_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class BackgroundReport:
    """What a turn the CLI ran by itself said, to hand back to the agent as a new input."""

    session_id: str
    record_end: int
    text: str


type ReportBackground = Callable[[BackgroundReport], Awaitable[None]]


# meiva:note
# A Claude Code CLI keeps the background work it started (an async sub-agent, a background Bash or a
# Monitor) inside its own process, so a turn that closes the process also kills that work. A session
# whose completed turn still has background work stays open here instead. The CLI answers each
# finished task in a turn of its own that no input started; nothing outside this process saw that
# turn, so its text goes back to the agent as a new system input and the agent's next foreground
# turn says what matters to the user. A foreground input that arrives meanwhile is delivered to the
# same process, behind any turn the CLI is running by itself, and proved from the record like any
# other turn. The session closes once the CLI reports no background work, or at `max_seconds`.
# meiva:link base/lm/harness/claude/docs/background-tasks.md
class HostClaudeResident:
    def __init__(
        self,
        session: ClaudeSession,
        *,
        session_id: str,
        generation: int,
        provider_home: Path,
        workspace: Path,
        report: ReportBackground,
        retire: Callable[[HostClaudeResident], Awaitable[None]],
        max_seconds: float,
    ) -> None:
        self._session, self.session_id, self.generation = session, session_id, generation
        self._home, self._workspace = provider_home, workspace
        self._report, self._retire, self._max_seconds = report, retire, max_seconds
        self._wanted: asyncio.Queue[BridgeEvent] | None = None
        self._own_turns: dict[str, TurnStarted] = {}
        self._changed = asyncio.Event()
        self._ended = False
        self._closing = False

    def start(self, tasks: asyncio.TaskGroup) -> None:
        self._session.route_unsolicited(partial(self._unanswered, tasks))
        _ = tasks.create_task(self._serve())
        _ = tasks.create_task(self._watch())

    def _unanswered(self, tasks: asyncio.TaskGroup, event: UnsolicitedOutput) -> None:
        if not self._closing:
            _ = tasks.create_task(self._hand_back(event.text))

    @property
    def usable(self) -> bool:
        return not (self._ended or self._closing or self._wanted is not None)

    async def _serve(self) -> None:
        try:
            async for event in self._session.events():
                await self._route(event)
                self._changed.set()
        except Exception:
            logger.opt(exception=True).warning("Resident Claude session stopped")
        finally:
            self._ended = True
            self._changed.set()
            if self._wanted is not None:
                self._wanted.put_nowait(SessionFailed(error="Resident Claude session stopped"))

    async def _route(self, event: BridgeEvent) -> None:
        if isinstance(event, TurnStarted) and event.origin is TurnOrigin.HARNESS and not event.keys:
            self._own_turns[event.turn_id] = event
            return
        own = getattr(event, "turn_id", None) in self._own_turns
        if isinstance(event, TurnCompleted) and own:
            del self._own_turns[event.turn_id]
            await self._hand_back(event.text, completed=event)
        elif self._wanted is not None and not own:
            self._wanted.put_nowait(event)

    async def _hand_back(self, text: str, *, completed: TurnCompleted | None = None) -> None:
        if completed is not None and (completed.is_error or completed.interrupted):
            text = text or "The turn ended with an error before it replied."
        floor = await asyncio.to_thread(
            capture_claude_record_floor, self._home, self._workspace, self.session_id
        )
        if isinstance(floor, LocatorMiss):
            logger.warning("Claude background reply has no readable record: {}", floor.reason)
            return
        await self._report(BackgroundReport(self.session_id, floor.offset, text.strip()))

    async def _watch(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._max_seconds
        while not self._ended:
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(self._changed.wait(), timeout=_IDLE_POLL_SECONDS)
            self._changed.clear()
            if self._wanted is not None or self._own_turns:
                continue
            if not self._session.background_work() or loop.time() >= deadline:
                break
        await self._retire(self)

    async def turn(
        self,
        input: HarnessInput,
        *,
        tools: HostToolLaunch | None = None,
        drafts: ProviderReplyDrafts | None = None,
        work: ProviderWorkSteps | None = None,
        steering: ProviderChatSteering | None = None,
        observe_claude_rate_limit: ClaudeRateLimitObserver | None = None,
    ) -> HostHarnessOutcome:
        unavailable = HostHarnessOutcome("not_submitted", self.session_id, RESIDENT_UNAVAILABLE)
        if not self.usable:
            return unavailable
        events = self._wanted = asyncio.Queue[BridgeEvent]()
        try:
            while self._own_turns and not self._ended:
                self._changed.clear()
                _ = await self._changed.wait()
            floor = await asyncio.to_thread(
                capture_claude_record_floor, self._home, self._workspace, self.session_id
            )
            if self._ended or isinstance(floor, LocatorMiss):
                return unavailable
            outcome = await self._deliver(
                input, events, tools, drafts, work, steering, observe_claude_rate_limit
            )
        finally:
            self._wanted = None
            self._changed.set()
        return replace(
            outcome,
            record_floor=floor,
            following=tuple(replace(turn, record_floor=floor) for turn in outcome.following),
        )

    async def _deliver(
        self,
        input: HarnessInput,
        events: asyncio.Queue[BridgeEvent],
        tools: HostToolLaunch | None,
        drafts: ProviderReplyDrafts | None,
        work: ProviderWorkSteps | None,
        steering: ProviderChatSteering | None,
        observe_claude_rate_limit: ClaudeRateLimitObserver | None,
    ) -> HostHarnessOutcome:
        observed = ObservedHostTurn(drafts=drafts, work=work, steering=steering)
        submitted = False
        registrations = ExitStack()

        def prepare(entry: HarnessInput) -> HarnessInput:
            nonlocal submitted
            if tools is not None:
                registrations.enter_context(tools.register(self._session.cli_pid))
            submitted = True
            return entry

        try:
            with registrations:
                await self._session.deliver((prepare(input),))
                return await observed.wait(
                    self._session,
                    input.key,
                    self.session_id,
                    events=queued_events(events),
                    observe_claude_rate_limit=observe_claude_rate_limit,
                )
        except asyncio.CancelledError:
            if submitted:
                await interrupt_provider_turn(self._session, observed.turn_id)
            raise
        except Exception as error:
            if submitted:
                await interrupt_provider_turn(self._session, observed.turn_id)
            status = "unknown" if submitted else "not_submitted"
            return HostHarnessOutcome(status, self.session_id, type(error).__name__)

    async def close(self) -> bool:
        """Stop the CLI and its background work; True when the process tree is confirmed gone."""
        self._closing = True
        await self._session.close()
        return self._session.close_isolated is True

    def schedule_work(self) -> tuple[BackgroundItem, ...]:
        return () if self._ended or self._closing else self._session.background_work().items

    def open_work(self) -> tuple[BackgroundItem, ...]:
        """What the CLI still runs, read in any state: closing it now would stop this work."""
        return self._session.background_work().items

    @property
    def has_background_work(self) -> bool:
        return not self._ended and bool(self._session.background_work())
