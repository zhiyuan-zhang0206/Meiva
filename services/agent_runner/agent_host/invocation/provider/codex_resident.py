from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from base.lm.harness import (
    BridgeEvent,
    CompactWhileRunningError,
    ContextUsage,
    HarnessCompactError,
    HarnessInput,
    SessionFailed,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.base_session import SessionClock
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.delivery import InputPreparation
from base.lm.harness.session import BackgroundItem, ResumeIdentityMismatchError
from base.log import logger

from .codex_record import CodexHostRecordError, CodexRecordFloor, capture_codex_record_floor
from .context_window import ContextWindow, WindowRequest
from .foreground import (
    ClaudeRateLimitObserver,
    HostHarnessOutcome,
    ObservedHostTurn,
    ProviderChatSteering,
)
from .host_turn import (
    HostHarnessConfig,
    interrupt_provider_turn,
    opened_identity,
    queued_events,
)
from .reply_stream import ProviderReplyDrafts
from .sdk_tools import HostToolLaunch, ProcessSDKRegistration
from .window_record import WindowRecord
from .work_steps import ProviderWorkSteps

# meiva:link base/lm/harness/docs/host-turn.md

CODEX_RESIDENT_UNAVAILABLE = "Codex resident app-server is unavailable"


# meiva:note
# The agent's one Codex app-server. The agent's first turn opens it and every later turn reuses it:
# the app-server's `unified_exec` commands and `spawnAgent` child threads live inside this process
# and die with it, so a process per turn would stop them at the end of their turn. Codex 0.166.0 was
# recorded neither waking its parent thread when a background command or a child thread finishes
# nor starting a turn of its own: the parent reads those results in its next turn. A turn the parent
# begins by itself anyway is logged and left unpublished. The process ends only when the host closes
# it (`HostResidents` holds that policy) or when it dies: a dead app-server ends the resident at
# once, so its work stops counting and the next input resumes the thread in a fresh app-server.
# meiva:link base/lm/harness/codex/docs/codex.md
class HostCodexResident:
    kind = "codex"

    def __init__(
        self,
        session: CodexSession,
        *,
        session_id: str | None,
        identity: object,
        provider_home: Path,
        ended: Callable[[HostCodexResident], None],
        on_context_usage: Callable[[ContextUsage], None] | None = None,
    ) -> None:
        self._session, self.session_id = session, session_id
        self.identity = identity
        self._home, self._on_end = provider_home, ended
        self._on_context_usage = on_context_usage
        # A thread with a rollout: every later turn's proof starts from a floor captured before it.
        self._recorded = session_id is not None
        self._wanted: asyncio.Queue[BridgeEvent] | None = None
        self._changed = asyncio.Event()
        self._registration = ProcessSDKRegistration()
        self._window = ContextWindow(resumed=session_id is not None)
        self._window_record = WindowRecord()
        self._ended = False
        self._closing = False
        self._submitted = False
        self._interrupted: str | None = None

    async def open(self, tasks: asyncio.TaskGroup) -> HostHarnessOutcome | None:
        """Start the app-server and its reader; an outcome says why no input could be submitted."""
        try:
            await self._session.start(resume=self.session_id)
            self.session_id = opened_identity(self._session, self.session_id)
        except ResumeIdentityMismatchError:
            self._ended = True
            return HostHarnessOutcome("resume_mismatch", self.session_id)
        except Exception as error:
            logger.opt(exception=error).warning("Codex resident app-server did not start")
            self._ended = True
            return HostHarnessOutcome("not_submitted", self.session_id, type(error).__name__)
        _ = tasks.create_task(self._serve())
        return None

    @property
    def usable(self) -> bool:
        return not (self._ended or self._closing or self._wanted is not None)

    @property
    def ended(self) -> bool:
        return self._ended or self._closing

    @property
    def in_turn(self) -> bool:
        return self._wanted is not None

    @property
    def submitted(self) -> bool:
        """The input of the turn now running, or of the last one, reached the app-server."""
        return self._submitted

    @property
    def interruptible(self) -> bool:
        return self._wanted is not None and self._submitted and not self.ended

    @property
    def pid(self) -> int | None:
        return self._session.cli_pid

    # meiva:note
    # The in-band interrupt: `turn/interrupt` on the app-server's own connection. It ends the turn's
    # foreground commands and leaves background commands and child threads running; the turn then
    # settles as interrupted. False means the turn did not end in time; the caller closes it then.
    # meiva:link base/lm/harness/codex/docs/codex.md
    async def interrupt(self, seconds: float) -> bool:
        self._interrupted = "The turn was interrupted in the agent's Codex app-server"
        try:
            async with asyncio.timeout(seconds):
                sent = False
                while self._foreground_open():
                    self._changed.clear()
                    sent = sent or (await self._session.interrupt()).turn_id is not None
                    if self._foreground_open():
                        _ = await self._changed.wait()
        except Exception as error:
            logger.opt(exception=error).warning("Codex app-server did not settle the interrupt")
            return False
        return not self._ended

    def _foreground_open(self) -> bool:
        return self._wanted is not None and not self._ended

    def interrupt_closes(self, detail: str) -> None:
        """The interrupt fell back to closing the app-server: the turn says so when it ends."""
        self._interrupted = detail

    async def _serve(self) -> None:
        try:
            async for event in self._session.events():
                if isinstance(event, ContextUsage) and self._on_context_usage is not None:
                    self._on_context_usage(event)
                await self._window.observe(event, self._session.steer)
                if self._wanted is not None:
                    self._wanted.put_nowait(event)
                elif isinstance(event, TurnStarted) and event.origin is TurnOrigin.HARNESS:
                    logger.warning(
                        "Codex thread {} began a turn of its own; it is not published",
                        self.session_id,
                    )
                self._changed.set()
                if isinstance(event, SessionFailed) and event.stream_end is not None:
                    break
        except Exception:
            logger.opt(exception=True).warning("Resident Codex session stopped")
        finally:
            dead = not self._closing
            self._ended = True
            self._changed.set()
            if self._wanted is not None:
                self._wanted.put_nowait(SessionFailed(error="Resident Codex session stopped"))
            if dead:
                logger.warning("Codex resident app-server for thread {} ended", self.session_id)
                self._on_end(self)

    async def compact(self) -> str:
        session_id = self.session_id
        if self.ended or session_id is None:
            raise HarnessCompactError("resident Codex session is unavailable")
        while True:
            try:
                await self._compact_session()
                return session_id
            except CompactWhileRunningError as error:
                if self.ended:
                    raise HarnessCompactError("resident Codex session is unavailable") from error
                self._changed.clear()
                try:
                    await self._compact_session()
                    return session_id
                except CompactWhileRunningError:
                    _ = await self._changed.wait()

    async def _compact_session(self) -> None:
        try:
            await self._session.compact()
        except CompactWhileRunningError:
            raise
        except HarnessCompactError:
            raise
        except Exception as error:
            raise HarnessCompactError(f"{type(error).__name__}: {error}") from error

    async def turn(
        self,
        input: HarnessInput,
        *,
        tools: HostToolLaunch | None = None,
        drafts: ProviderReplyDrafts | None = None,
        work: ProviderWorkSteps | None = None,
        steering: ProviderChatSteering | None = None,
        observe_claude_rate_limit: ClaudeRateLimitObserver | None = None,
        prepare_input: InputPreparation | None = None,
        window: WindowRequest | None = None,
    ) -> HostHarnessOutcome:
        del observe_claude_rate_limit
        session_id = self.session_id
        if not self.usable or session_id is None:
            return HostHarnessOutcome("not_submitted", session_id, CODEX_RESIDENT_UNAVAILABLE)
        self._submitted, self._interrupted = False, None
        events = self._wanted = asyncio.Queue[BridgeEvent]()
        try:
            floor: CodexRecordFloor | None = None
            if self._recorded:
                try:
                    floor = await asyncio.to_thread(
                        capture_codex_record_floor,
                        self._home,
                        session_id,
                        opened_rollout_path=self._session.opened_rollout_path,
                    )
                except CodexHostRecordError as error:
                    return HostHarnessOutcome("not_submitted", session_id, str(error))
            self._recorded = True
            prepared = await self._window.prepare(
                input,
                window,
                read_compaction=lambda: asyncio.to_thread(
                    self._window_record.codex_pending, self._home, session_id
                ),
            )
            outcome = await self._deliver(
                prepared, events, session_id, tools, drafts, work, steering, prepare_input
            )
        finally:
            self._window.finish()
            self._wanted = None
            self._changed.set()
        if self._interrupted is not None and outcome.status != "completed":
            outcome = replace(outcome, status="interrupted", detail=self._interrupted, following=())
        return replace(outcome, codex_floor=floor)

    async def _deliver(
        self,
        input: HarnessInput,
        events: asyncio.Queue[BridgeEvent],
        session_id: str,
        tools: HostToolLaunch | None,
        drafts: ProviderReplyDrafts | None,
        work: ProviderWorkSteps | None,
        steering: ProviderChatSteering | None,
        prepare_input: InputPreparation | None,
    ) -> HostHarnessOutcome:
        observed = ObservedHostTurn(drafts=drafts, work=work, steering=steering)
        submitted = False

        def prepare(entry: HarnessInput) -> HarnessInput:
            nonlocal submitted
            self._registration.follow(tools, self._session.cli_pid)
            submitted = self._submitted = True
            return entry if prepare_input is None else prepare_input(entry)

        try:
            await self._session.deliver((prepare(input),))
            return await observed.wait(
                self._session, input.key, session_id, events=queued_events(events)
            )
        except asyncio.CancelledError:
            if submitted:
                await interrupt_provider_turn(self._session, observed.turn_id)
            raise
        except Exception as error:
            logger.opt(exception=error).warning("Codex turn in thread {} failed", session_id)
            if submitted:
                await interrupt_provider_turn(self._session, observed.turn_id)
            status = "unknown" if submitted else "not_submitted"
            return HostHarnessOutcome(status, session_id, type(error).__name__)

    async def close(self) -> bool:
        """Stop the app-server and its background work; True when its process tree is gone."""
        self._closing = True
        try:
            await self._session.close()
        finally:
            self._registration.close()
        return self._session.close_isolated is True

    def schedule_work(self) -> tuple[BackgroundItem, ...]:
        return () if self.ended else self._session.background_work().items

    def open_work(self) -> tuple[BackgroundItem, ...]:
        """What the app-server still runs, read in any state: closing it now would stop this."""
        return self._session.background_work().items


class OpenCodexSession(Protocol):
    """Opens the agent's Codex app-server session; the host passes `open_host_codex_session`."""

    def __call__(
        self, config: HostHarnessConfig, clock: SessionClock, *, live_reply: bool
    ) -> CodexSession: ...
