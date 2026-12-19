from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

from base.lm.harness import (
    BridgeEvent,
    CompactWhileRunningError,
    ContextUsage,
    HarnessCompactError,
    HarnessInput,
    InputInContext,
    SessionFailed,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.base_session import SessionClock
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.transcript.output_evidence import (
    ClaudeRecordFloor,
    LocatorMiss,
    capture_claude_record_floor,
)
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.delivery import InputPreparation
from base.lm.harness.session import BackgroundItem, ResumeIdentityMismatchError
from base.log import logger

from .claude_record import ClaudeHostRecord, ClaudeHostRecordError, prove_cli_turns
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
    open_host_claude_session,
    opened_identity,
    queued_events,
)
from .reply_stream import ProviderReplyDrafts
from .sdk_tools import HostToolLaunch, ProcessSDKRegistration
from .window_record import WindowRecord
from .work_steps import ProviderWorkSteps

# meiva:link base/lm/harness/docs/host-turn.md

RESIDENT_UNAVAILABLE = "Claude resident session is unavailable"


# meiva:note
# Handed each turn the CLI ran by itself, proved from the record, to put it on the agent's timeline.
type ReportCliTurn = Callable[[ClaudeHostRecord], Awaitable[None]]


# meiva:note
# The agent's one Claude Code CLI. The agent's first turn opens it and every later turn reuses it:
# the CLI's background work (a background Bash, an async sub-agent, a Monitor) and its timers
# (ScheduleWakeup, CronCreate) live inside this process, so a process per turn would stop them.
# Every foreground input is written to the CLI at once, also while the CLI runs a turn of its own:
# the CLI owns its queue (decision 2026-12-18, rule 3). It either joins the input to that turn at a
# tool boundary, and the input then settles from that turn's record (the floor the resident held
# before the turn, `absorbed`), or runs it as the next turn, proved from the floor captured before
# the delivery. The CLI answers finished work and fired timers in turns of its own that no input
# started; each one that took no input of ours is proved from the record by its opening row once it
# closes and written to the agent's timeline as a CLI turn, never handed back to the agent as an
# input. The process ends only when the host closes it (`HostResidents` holds that policy) or when the CLI dies: a dead CLI ends the resident at
# once, so its work stops counting and the next input starts a fresh CLI on the same record.
# meiva:link base/lm/harness/claude/docs/background-tasks.md
class HostClaudeResident:
    kind = "claude"

    def __init__(
        self,
        session: ClaudeSession,
        *,
        session_id: str,
        fresh: bool,
        identity: object,
        provider_home: Path,
        workspace: Path,
        report: ReportCliTurn,
        ended: Callable[[HostClaudeResident], None],
        on_context_usage: Callable[[ContextUsage], None] | None = None,
    ) -> None:
        self._session, self.session_id = session, session_id
        self.identity = identity
        self._fresh = fresh
        self._home, self._workspace = provider_home, workspace
        self._report, self._on_end = report, ended
        self._on_context_usage = on_context_usage
        self._wanted: asyncio.Queue[BridgeEvent] | None = None
        self._own_turns: dict[str, ClaudeRecordFloor | None] = {}
        self._idle_floor: ClaudeRecordFloor | None = None
        # Where the record ended when this CLI began, and the turns of its own already reported: only
        # turns after that point are this process's own.
        self._since = 0
        self._reported: set[str] = set()
        self._changed = asyncio.Event()
        self._registration = ProcessSDKRegistration()
        self._window = ContextWindow(resumed=not fresh)
        self._window_record = WindowRecord()
        self._ended = False
        self._closing = False
        self._submitted = False
        self._interrupted: str | None = None
        self._wanted_key: str | None = None
        # The floor of the CLI's own turn that took the running input, once it took it.
        self._absorbed: tuple[ClaudeRecordFloor | None] | None = None

    async def open(self, tasks: asyncio.TaskGroup) -> HostHarnessOutcome | None:
        """Start the CLI and its reader; an outcome says why no input could be submitted."""
        try:
            await self._session.start(resume=None if self._fresh else self.session_id)
            await self._settle_floor()
            _ = opened_identity(self._session, self.session_id)
            self._since = 0 if self._idle_floor is None else self._idle_floor.offset
        except ResumeIdentityMismatchError:
            self._ended = True
            return HostHarnessOutcome("resume_mismatch", self.session_id)
        except Exception as error:
            logger.opt(exception=error).warning("Claude resident CLI did not start")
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
        return self._wanted is not None or bool(self._own_turns)

    @property
    def submitted(self) -> bool:
        """The input of the turn now running, or of the last one, reached the CLI."""
        return self._submitted

    @property
    def interruptible(self) -> bool:
        return self._wanted is not None and self._submitted and not self.ended

    # meiva:note
    # The in-band interrupt: a `control_request` of subtype `interrupt` on the CLI's own stream. The
    # CLI ends the foreground turn and keeps running, with its background Bash, async sub-agents and
    # timers. The turn then settles as interrupted. False means the CLI neither acknowledged the
    # request nor ended the turn in time; the caller closes it then.
    # meiva:link base/lm/harness/claude/docs/background-tasks.md
    async def interrupt(self, seconds: float) -> bool:
        self._interrupted = "The turn was interrupted in the agent's Claude Code CLI"
        try:
            async with asyncio.timeout(seconds):
                sent = False
                while self._foreground_open():
                    self._changed.clear()
                    # Before the CLI opens the turn there is nothing to interrupt yet.
                    sent = sent or (await self._session.interrupt()).turn_id is not None
                    if self._foreground_open():
                        _ = await self._changed.wait()
        except Exception as error:
            logger.opt(exception=error).warning("Claude CLI did not settle the interrupt")
            return False
        return not self._ended

    def _foreground_open(self) -> bool:
        return self._wanted is not None and not self._ended

    def interrupt_closes(self, detail: str) -> None:
        """The interrupt fell back to closing the CLI: the turn says so when it ends."""
        self._interrupted = detail

    @property
    def pid(self) -> int | None:
        return self._session.cli_pid

    async def _serve(self) -> None:
        try:
            async for event in self._session.events():
                if isinstance(event, ContextUsage) and self._on_context_usage is not None:
                    self._on_context_usage(event)
                await self._route(event)
                self._changed.set()
                if isinstance(event, SessionFailed) and event.stream_end is not None:
                    break
        except Exception:
            logger.opt(exception=True).warning("Resident Claude session stopped")
        finally:
            dead = not self._closing
            self._ended = True
            self._own_turns.clear()
            self._changed.set()
            if self._wanted is not None:
                self._wanted.put_nowait(SessionFailed(error="Resident Claude session stopped"))
            if dead:
                logger.warning("Claude resident CLI for session {} ended", self.session_id)
                self._on_end(self)

    async def compact(self) -> str:
        if self.ended:
            raise HarnessCompactError("resident Claude session is unavailable")
        while True:
            try:
                await self._compact_session()
                return self.session_id
            except CompactWhileRunningError as error:
                if self.ended:
                    raise HarnessCompactError("resident Claude session is unavailable") from error
                self._changed.clear()
                try:
                    await self._compact_session()
                    return self.session_id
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

    async def _route(self, event: BridgeEvent) -> None:
        await self._window.observe(event, self._session.steer)
        if isinstance(event, TurnStarted) and event.origin is TurnOrigin.HARNESS and not event.keys:
            self._own_turns[event.turn_id] = self._idle_floor
            return
        turn_id = getattr(event, "turn_id", None)
        if (
            isinstance(event, InputInContext)
            and self._wanted is not None
            and event.key == self._wanted_key
            and event.turn_id in self._own_turns
        ):
            # The CLI joined the input to a turn of its own: that turn now answers the input.
            self._absorbed = (self._own_turns.pop(event.turn_id),)
        own = turn_id in self._own_turns
        if isinstance(event, TurnCompleted) and own:
            _ = self._own_turns.pop(event.turn_id)
            await self._settle_own(event)
        elif self._wanted is not None and not own:
            self._wanted.put_nowait(event)
        if isinstance(event, TurnCompleted):
            await self._settle_floor()

    async def _settle_floor(self) -> None:
        """Hold the record end between turns: the floor of a turn the CLI starts next by itself."""
        floor = await asyncio.to_thread(
            capture_claude_record_floor, self._home, self._workspace, self.session_id
        )
        self._idle_floor = floor if isinstance(floor, ClaudeRecordFloor) else None

    async def _settle_own(self, completed: TurnCompleted) -> None:
        if completed.is_error or completed.interrupted:
            logger.warning("Claude turn of its own in session {} did not complete", self.session_id)
            return
        try:
            records = await asyncio.to_thread(
                prove_cli_turns,
                self._home,
                self._workspace,
                self.session_id,
                since=self._since,
                known=frozenset(self._reported),
            )
        except (ClaudeHostRecordError, OSError, ValueError) as error:
            logger.warning("Claude turn of its own has no proved record: {}", error)
            return
        for record in records:
            await self._report(record)
            self._reported.add(record.turn_id)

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
        unavailable = HostHarnessOutcome("not_submitted", self.session_id, RESIDENT_UNAVAILABLE)
        if not self.usable:
            return unavailable
        self._submitted, self._interrupted = False, None
        self._wanted_key, self._absorbed = input.key, None
        events = self._wanted = asyncio.Queue[BridgeEvent]()
        try:
            floor: ClaudeRecordFloor | None = None
            if not self._fresh:
                read = await asyncio.to_thread(
                    capture_claude_record_floor, self._home, self._workspace, self.session_id
                )
                if isinstance(read, LocatorMiss):
                    detail = f"unproved resume record: {read.reason}"
                    return HostHarnessOutcome("not_submitted", self.session_id, detail)
                floor = read
            self._fresh = False
            prepared = await self._window.prepare(
                input,
                window,
                read_compaction=lambda: asyncio.to_thread(
                    self._window_record.claude_pending,
                    self._home,
                    self._workspace,
                    self.session_id,
                ),
            )
            _ = opened_identity(self._session, self.session_id)
            outcome = await self._deliver(
                prepared,
                events,
                tools,
                drafts,
                work,
                steering,
                observe_claude_rate_limit,
                prepare_input,
            )
        except ResumeIdentityMismatchError:
            return HostHarnessOutcome("resume_mismatch", self.session_id)
        finally:
            self._window.finish()
            self._wanted = self._wanted_key = None
            self._changed.set()
        if self._interrupted is not None and outcome.status != "completed":
            outcome = replace(outcome, status="interrupted", detail=self._interrupted, following=())
        if self._absorbed is not None:
            return replace(outcome, record_floor=self._absorbed[0], absorbed=True)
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
        try:
            await self._session.close()
        finally:
            self._registration.close()
        return self._session.close_isolated is True

    def schedule_work(self) -> tuple[BackgroundItem, ...]:
        return () if self.ended else self._session.background_work().items

    def open_work(self) -> tuple[BackgroundItem, ...]:
        """What the CLI still runs, read in any state: closing it now would stop this work."""
        return self._session.background_work().items


def claude_resident(
    config: HostHarnessConfig,
    clock: SessionClock,
    input_key: str,
    resume: str | None,
    *,
    identity: object,
    live_reply: bool,
    report: ReportCliTurn,
    ended: Callable[[HostClaudeResident], None],
    on_context_usage: Callable[[ContextUsage], None] | None = None,
) -> HostClaudeResident | HostHarnessOutcome:
    """A CLI for `resume`, or for the fresh session `input_key` names; an outcome refuses it."""
    expected = resume or key_uuid(f"host-session:{input_key}")
    if resume is None:
        record = project_record_path(config.provider_home, config.workspace, expected)
        if record.exists() or record.is_symlink():
            return HostHarnessOutcome("unknown", expected, "fresh session already has a record")
    session = open_host_claude_session(
        config, clock, fresh=expected if resume is None else None, live_reply=live_reply
    )
    return HostClaudeResident(
        session,
        session_id=expected,
        fresh=resume is None,
        identity=identity,
        provider_home=config.provider_home,
        workspace=config.workspace,
        report=report,
        ended=ended,
        on_context_usage=on_context_usage,
    )
