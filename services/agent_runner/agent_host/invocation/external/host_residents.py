from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import replace
from functools import partial
from hashlib import sha256
from sqlite3 import Error as SQLiteError
from uuid import UUID

import psutil

from base.agents.inbox.host_write import NotCurrentHostError
from base.api_contracts.agent_contract import Harness
from base.lm.harness import ContextUsage, HarnessCompactError, HarnessInput
from base.lm.harness.base_session import SessionClock
from base.lm.harness.delivery import InputPreparation
from base.lm.harness.session import BackgroundItem
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnResult
from services.agent_runner.agent_host.invocation.provider.claude_record import ClaudeHostRecord
from services.agent_runner.agent_host.invocation.provider.claude_resident import (
    RESIDENT_UNAVAILABLE,
    HostClaudeResident,
    claude_resident,
)
from services.agent_runner.agent_host.invocation.provider.codex_resident import (
    CODEX_RESIDENT_UNAVAILABLE,
    HostCodexResident,
    OpenCodexSession,
)
from services.agent_runner.agent_host.invocation.provider.context_window import (
    ContextUsageStore,
    WindowRequest,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    HostHarnessOutcome,
    ProviderChatSteering,
    open_host_codex_session,
    validate_directories,
)
from services.agent_runner.agent_host.invocation.provider.reply_stream import (
    ProviderReplyDrafts,
    VisibleDraft,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps
from services.agent_runner.agent_host.invocation.settlement.cli_turns import record_cli_turn
from services.agent_runner.agent_host.invocation.settlement.recovery import stage_stop_note

from .host_record import cli_turn_result, cli_turn_usage
from .resident_policy import ResidentPolicy, ResidentState, evictions

# meiva:link base/lm/harness/docs/background-work.md

type Resident = HostClaudeResident | HostCodexResident
# Told of each turn a CLI ran by itself once it is on the timeline: the agent, the inbox id the
# turn follows and the model calls recorded with it.
type CliTurnObserver = Callable[[UUID, int, tuple[HostUsageRow, ...]], None]
# What a resident answers when it died before the input reached it: the turn retries once.
_UNAVAILABLE = frozenset({RESIDENT_UNAVAILABLE, CODEX_RESIDENT_UNAVAILABLE})
# How often the sweep records the memory of each resident CLI's process tree.
MEMORY_RECORD_SECONDS = 600.0


def _unregistered(_pid: int | None) -> AbstractContextManager[None]:
    raise AssertionError("A resident identity never registers a process")


def process_tree_rss(pid: int) -> int | None:
    """The resident set size of a CLI and its descendants, in bytes; None once it is gone."""
    try:
        root = psutil.Process(pid)
        tree = (root, *root.children(recursive=True))
    except psutil.Error:
        return None
    total = 0
    for process in tree:
        try:
            # psutil leaves memory_info unannotated; its `rss` field is an int on every platform.
            rss: int = process.memory_info().rss  # pyright: ignore[reportAny]
            total += rss
        except psutil.Error:
            continue
    return total


def _identity(config: HostHarnessConfig, *, live_reply: bool) -> tuple[object, ...]:
    """What shapes the CLI and its SDK registration: a change reopens it."""
    tools = config.tools
    launch = None if tools is None else replace(tools, register=_unregistered)
    return replace(config, tools=None, observe_claude_rate_limit=None), launch, live_reply


class HostResidents:
    """Each Claude Code or Codex agent's one CLI on this host, and when the host closes it."""

    def __init__(
        self,
        writes: HostLocalWrites,
        clock: SessionClock,
        *,
        policy: ResidentPolicy | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        record_writer: Callable[[UUID, int | None], None] | None = None,
        isolate_writer: Callable[[UUID], bool] | None = None,
        open_codex: OpenCodexSession = open_host_codex_session,
        prices: PriceBook | None = None,
        context_usage: ContextUsageStore | None = None,
    ) -> None:
        self._writes, self._clock = writes, clock
        # Prices the model calls of a turn the CLI ran by itself.
        self._prices = PriceBook(load_archive(), {}) if prices is None else prices
        self._open_codex = open_codex
        self._record_writer = record_writer
        self._isolate_writer = isolate_writer
        self._policy = policy or ResidentPolicy()
        self._monotonic = monotonic
        self._live: dict[UUID, Resident] = {}
        self._used: dict[UUID, float] = {}
        self._memory_recorded: float | None = None
        self._turning: set[UUID] = set()
        self._closing: dict[UUID, asyncio.Task[None]] = {}
        # The background work a stop ended under a running turn, until that turn's settlement
        # takes it into the stop's one System Note (`stopped_work`).
        self._stopped: dict[UUID, tuple[str, ...]] = {}
        self._tasks: asyncio.TaskGroup | None = None
        self._closes: asyncio.TaskGroup | None = None
        self._context_usage = context_usage or ContextUsageStore()
        self.on_cli_turn: CliTurnObserver | None = None

    def bind(self, tasks: asyncio.TaskGroup | None) -> None:
        self._tasks = tasks

    # meiva:note
    # Closing a CLI runs in a group of its own, outside the provider group: a provider task that fails
    # aborts that group and cancels its tasks, and a close it cancelled halfway would leave the CLI
    # and its background work running. A close never raises (`_finish`), so this group never aborts,
    # and leaving the scope closes every resident and waits for each close.
    @asynccontextmanager
    async def closing(self) -> AsyncGenerator[None]:
        async with asyncio.TaskGroup() as closes:
            self._closes = closes
            try:
                yield
            finally:
                try:
                    await self.close()
                finally:
                    self._closes = None

    async def run(
        self,
        agent: UUID,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        *,
        draft: VisibleDraft | None,
        work: ProviderWorkSteps,
        steering: ProviderChatSteering | None,
        prepare_input: InputPreparation | None = None,
        window: WindowRequest | None = None,
    ) -> HostHarnessOutcome:
        validate_directories(config)
        if resume is not None and str(UUID(resume)) != resume:
            raise ValueError("Host harness requires a canonical provider session UUID")
        outcome = HostHarnessOutcome("not_submitted", resume, RESIDENT_UNAVAILABLE)
        self._turning.add(agent)
        try:
            for _attempt in range(2):
                opened = await self._resident(agent, config, input, resume, draft)
                if isinstance(opened, HostHarnessOutcome):
                    return opened
                if self._record_writer is not None:
                    await asyncio.to_thread(self._record_writer, agent, opened.pid)
                outcome = await self._turn(
                    agent, opened, config, input, draft, work, steering, prepare_input, window
                )
                if outcome.status in ("completed", "interrupted"):
                    return outcome
                await self.retire(agent)
                if outcome.status != "not_submitted" or outcome.detail not in _UNAVAILABLE:
                    return outcome
            return outcome
        finally:
            self._turning.discard(agent)
            self._used[agent] = self._monotonic()

    async def _turn(
        self,
        agent: UUID,
        resident: Resident,
        config: HostHarnessConfig,
        input: HarnessInput,
        draft: VisibleDraft | None,
        work: ProviderWorkSteps,
        steering: ProviderChatSteering | None,
        prepare_input: InputPreparation | None,
        window: WindowRequest | None,
    ) -> HostHarnessOutcome:
        try:
            return await resident.turn(
                input,
                tools=config.tools,
                drafts=ProviderReplyDrafts(config.harness, draft),
                work=work,
                steering=steering,
                observe_claude_rate_limit=config.observe_claude_rate_limit,
                prepare_input=prepare_input,
                window=window,
            )
        except asyncio.CancelledError:
            if resident.submitted:
                lost = tuple(item.description for item in resident.open_work())
                if lost:
                    self._stopped[agent] = lost
                self._retire_soon(agent, resident, noted=True)
            raise

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        """Take the background work a stop ended under the agent's turn, for that turn's note."""
        return self._stopped.pop(agent, ())

    def context_usage(self, agent: UUID) -> ContextUsage | None:
        return self._context_usage.get(agent)

    async def compact(
        self,
        agent: UUID,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        *,
        draft: VisibleDraft | None,
    ) -> str:
        opened = await self._resident(agent, config, input, resume, draft)
        if isinstance(opened, HostHarnessOutcome):
            raise HarnessCompactError(opened.detail or RESIDENT_UNAVAILABLE)
        if self._record_writer is not None:
            await asyncio.to_thread(self._record_writer, agent, opened.pid)
        return await opened.compact()

    def interrupt(self, agent: UUID) -> bool:
        """End the agent's foreground turn in band and keep its CLI; False when none can take it."""
        resident = self._live.get(agent)
        if resident is None or not resident.interruptible or self._tasks is None:
            return False
        _ = self._tasks.create_task(self._interrupt(agent, resident))
        return True

    async def _interrupt(self, agent: UUID, resident: Resident) -> None:
        seconds = self._policy.interrupt_seconds
        if await resident.interrupt(seconds):
            return
        detail = (
            f"The {resident.kind} CLI did not settle the interrupt within {seconds:g} s, "
            "so the host closed it"
        )
        logger.warning("{} (session {})", detail, resident.session_id)
        resident.interrupt_closes(detail)
        if self._live.get(agent) is resident:
            await self.retire(agent)

    async def _resident(
        self,
        agent: UUID,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        draft: VisibleDraft | None,
    ) -> Resident | HostHarnessOutcome:
        if (closing := self._closing.get(agent)) is not None:
            await asyncio.shield(closing)
        identity = _identity(config, live_reply=draft is not None)
        current = self._live.get(agent)
        if current is not None:
            if current.usable and (current.session_id, current.identity) == (resume, identity):
                return current
            await self.retire(agent)
        if self._tasks is None:
            raise RuntimeError("The resident task group is not running")
        if self._isolate_writer is not None and not await asyncio.to_thread(
            self._isolate_writer, agent
        ):
            return HostHarnessOutcome(
                "not_submitted", resume, "The provider writer survived isolation"
            )
        resident = self._new(agent, config, input, resume, identity, draft)
        if isinstance(resident, HostHarnessOutcome):
            return resident
        failure = await resident.open(self._tasks)
        if failure is not None:
            _ = await self._close(resident)
            return failure
        self._live[agent] = resident
        self._used[agent] = self._monotonic()
        logger.info(
            "Opened the resident {} CLI {} for session {}",
            resident.kind,
            resident.pid,
            resident.session_id,
        )
        await self.sweep()
        return resident

    def _new(
        self,
        agent: UUID,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        identity: object,
        draft: VisibleDraft | None,
    ) -> Resident | HostHarnessOutcome:
        ended = partial(self._retire_soon, agent)
        on_context_usage = partial(self._context_usage.record, agent)
        live_reply = draft is not None
        if config.harness is Harness.CODEX:
            return HostCodexResident(
                self._open_codex(config, self._clock, live_reply=live_reply),
                session_id=resume,
                identity=identity,
                provider_home=config.provider_home,
                ended=ended,
                on_context_usage=on_context_usage,
            )
        if config.harness is not Harness.CLAUDE_CODE:
            raise ValueError(f"No resident CLI for harness {config.harness}")
        return claude_resident(
            config,
            self._clock,
            input.key,
            resume,
            identity=identity,
            live_reply=live_reply,
            report=partial(self._report, agent, config),
            ended=ended,
            on_context_usage=on_context_usage,
        )

    async def _report(
        self, agent: UUID, config: HostHarnessConfig, record: ClaudeHostRecord
    ) -> None:
        self._used[agent] = self._monotonic()
        try:
            result = await asyncio.to_thread(cli_turn_result, config, record)
            usage = await asyncio.to_thread(
                cli_turn_usage, config, result, self._prices, now=self._clock.now()
            )
            after = await asyncio.to_thread(self._record_cli_turn, agent, record, result, usage)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            logger.opt(exception=True).warning("Claude turn of its own could not be recorded")
            return
        if after is None or self.on_cli_turn is None:
            return
        try:
            await asyncio.to_thread(self.on_cli_turn, agent, after, usage)
        except Exception:
            logger.opt(exception=True).warning("A CLI turn observer failed")

    def _record_cli_turn(
        self,
        agent: UUID,
        record: ClaudeHostRecord,
        result: HostTurnResult,
        usage: tuple[HostUsageRow, ...],
    ) -> int | None:
        key = f"meiva.claude-cli-turn.v1:{record.session_id}:{record.turn_id}"
        with self._writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("A turn of the CLI's own needs the current host")
            return record_cli_turn(conn, key, result, now=self._clock.now(), usage=usage)

    def _retire_soon(self, agent: UUID, resident: Resident, *, noted: bool = False) -> None:
        """Close a resident from a callback or a cancelled turn, which cannot await the close.

        `noted` says the cancelled turn's settlement writes the stop's note, so the close does not.
        """
        if self._live.get(agent) is not resident or self._closes is None:
            return
        del self._live[agent]
        self._closing[agent] = self._closes.create_task(self._finish(agent, resident, noted=noted))

    async def retire(self, agent: UUID) -> None:
        resident, closes = self._live.pop(agent, None), self._closes
        if resident is not None and closes is None:
            await self._finish(agent, resident)
        elif resident is not None and closes is not None:
            self._closing[agent] = closes.create_task(self._finish(agent, resident))
        if (closing := self._closing.get(agent)) is not None:
            await asyncio.shield(closing)

    async def _finish(self, agent: UUID, resident: Resident, *, noted: bool = False) -> None:
        try:
            await self._stop(agent, resident, noted=noted)
        except Exception:
            logger.opt(exception=True).warning(
                "Resident {} session {} did not close cleanly", resident.kind, resident.session_id
            )
        finally:
            if self._closing.get(agent) is asyncio.current_task():
                del self._closing[agent]

    # meiva:note
    # The graceful stop of a CLI (decision 2026-12-18, rule 5). A running turn is interrupted in band
    # first: a cancelled turn sends the interrupt itself (`interrupt_provider_turn`), and an operator
    # interrupt that timed out already tried. The close then ends stdin, and the SDK terminates the
    # CLI only if it has not exited after its grace. What the stop ended goes into one System Note:
    # the cancelled turn's settlement writes it (`stopped_work`), any other stop writes it here.
    async def _stop(self, agent: UUID, resident: Resident, *, noted: bool) -> None:
        lost = () if noted else tuple(item.description for item in resident.open_work())
        if not await self._close(resident):
            logger.warning(
                "Resident {} session {} left processes behind", resident.kind, resident.session_id
            )
        if lost:
            digest = sha256("\n".join(lost).encode()).hexdigest()[:16]
            key = f"{resident.kind}-stopped:{resident.session_id}:{digest}"
            await self._note_stop(agent, key, lost)

    async def _note_stop(self, agent: UUID, key: str, lost: tuple[str, ...]) -> None:
        def stage() -> None:
            with self._writes.local_turn_transaction(agent, write=True) as (conn, state):
                if not state.writable:
                    raise NotCurrentHostError("A stop note needs the current host")
                stage_stop_note(conn, agent, interrupted=None, lost=lost, key=key)
            self._writes.waker.wake(agent)

        try:
            await asyncio.to_thread(stage)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            logger.opt(exception=True).warning("The stop note could not reach the inbox")

    async def _close(self, resident: Resident) -> bool:
        try:
            return await resident.close()
        except (OSError, RuntimeError, ValueError):
            logger.opt(exception=True).warning(
                "Resident {} session did not close cleanly", resident.kind
            )
            return True

    async def quiesce(self, agent: UUID) -> None:
        resident = self._live.get(agent)
        if resident is None:
            return
        try:
            with self._writes.local_turn_transaction(agent, write=False) as (_, state):
                current = state.writable
        except (NotCurrentHostError, OSError, SQLiteError):
            current = False
        if not current:
            await self.retire(agent)

    async def sweep(self) -> None:
        """Close what the policy no longer keeps (idle past the TTL) and record CLI memory."""
        for agent in tuple(self._live):
            await self.quiesce(agent)
        now = self._monotonic()
        if self._memory_recorded is None or now - self._memory_recorded >= MEMORY_RECORD_SECONDS:
            self._memory_recorded = now
            await asyncio.to_thread(self._record_memory)
        states = tuple(
            ResidentState(
                agent,
                self._used.get(agent, now),
                in_turn=agent in self._turning or resident.in_turn,
                holds_work=bool(resident.schedule_work()),
            )
            for agent, resident in self._live.items()
        )
        for agent in evictions(states, self._policy, now=now):
            logger.info("Closing the idle resident CLI of agent {}", agent)
            await self.retire(agent)

    def _record_memory(self) -> None:
        for agent, resident in tuple(self._live.items()):
            pid = resident.pid
            rss = None if pid is None or resident.ended else process_tree_rss(pid)
            if rss is not None:
                logger.info(
                    "Resident {} CLI {} of agent {} holds {} MiB",
                    resident.kind,
                    pid,
                    agent,
                    rss >> 20,
                )

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        resident = self._live.get(agent)
        if resident is None:
            return ()
        return resident.schedule_work()

    def resident_pid(self, agent: UUID) -> int | None:
        resident = self._live.get(agent)
        return None if resident is None or resident.ended else resident.pid

    async def close(self) -> None:
        for agent in tuple(self._live):
            await self.retire(agent)
        for agent in tuple(self._closing):
            await self.retire(agent)
