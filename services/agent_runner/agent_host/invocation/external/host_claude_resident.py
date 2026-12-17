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

from base.agents.inbox import sqlite_store
from base.agents.inbox.host_write import (
    AgentFrozenError,
    InboundRequest,
    Insert,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
    decide_inbound,
)
from base.lm.harness import HarnessInput
from base.lm.harness.base_session import SessionClock
from base.lm.harness.session import BackgroundItem
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HARNESS_TURN_KIND,
    HARNESS_TURN_PRINCIPAL,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import ClaudeHostRecord
from services.agent_runner.agent_host.invocation.provider.claude_resident import (
    RESIDENT_UNAVAILABLE,
    HostClaudeResident,
    claude_resident,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    HostHarnessOutcome,
    ProviderChatSteering,
    validate_directories,
)
from services.agent_runner.agent_host.invocation.provider.reply_stream import (
    ProviderReplyDrafts,
    VisibleDraft,
)
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps

from .resident_policy import ResidentPolicy, ResidentState, evictions

# meiva:link base/lm/harness/claude/docs/background-tasks.md


def background_stopped_text(items: tuple[BackgroundItem, ...]) -> str:
    listed = "\n".join(f"- {item.description}" for item in items)
    return (
        "The host closed the Claude Code process of this session (a host restart or deploy, a "
        "configuration change, an operator stop, the host's bound on open sessions, or the CLI "
        "exiting), and that stopped the background work it "
        f"still ran:\n\n{listed}\n\n"
        "Nothing will report back from that work. Check its state yourself, tell the user if it "
        "matters, and start again whatever is still needed."
    )


def _unregistered(_pid: int | None) -> AbstractContextManager[None]:
    raise AssertionError("A resident identity never registers a process")


def _unrenewed(_pid: int | None) -> None:
    raise AssertionError("A resident identity never renews grants")


def _identity(config: HostHarnessConfig, *, live_reply: bool) -> tuple[object, ...]:
    """What shapes the CLI and its SDK registration (sdk_disable included): a change reopens it."""
    tools = config.tools
    launch = (
        None if tools is None else replace(tools, register=_unregistered, renew_grants=_unrenewed)
    )
    return replace(config, tools=None, observe_claude_rate_limit=None), launch, live_reply


class HostClaudeResidents:
    """Each Claude agent's one CLI on this host, and when the host closes it."""

    def __init__(
        self,
        writes: HostLocalWrites,
        clock: SessionClock,
        *,
        policy: ResidentPolicy | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        record_writer: Callable[[UUID, int | None], None] | None = None,
    ) -> None:
        self._writes, self._clock = writes, clock
        self._record_writer = record_writer
        self._policy = policy or ResidentPolicy()
        self._monotonic = monotonic
        self._live: dict[UUID, HostClaudeResident] = {}
        self._used: dict[UUID, float] = {}
        self._turning: set[UUID] = set()
        self._closing: dict[UUID, asyncio.Task[None]] = {}
        self._tasks: asyncio.TaskGroup | None = None
        self._closes: asyncio.TaskGroup | None = None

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
        generation: int,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        *,
        draft: VisibleDraft | None,
        work: ProviderWorkSteps,
        steering: ProviderChatSteering | None,
    ) -> HostHarnessOutcome:
        validate_directories(config)
        if resume is not None and str(UUID(resume)) != resume:
            raise ValueError("Host harness requires a canonical provider session UUID")
        outcome = HostHarnessOutcome("not_submitted", resume, RESIDENT_UNAVAILABLE)
        self._turning.add(agent)
        try:
            for _attempt in range(2):
                opened = await self._resident(agent, generation, config, input, resume, draft)
                if isinstance(opened, HostHarnessOutcome):
                    return opened
                if self._record_writer is not None:
                    await asyncio.to_thread(self._record_writer, agent, opened.pid)
                outcome = await self._turn(agent, opened, config, input, draft, work, steering)
                if outcome.status in ("completed", "interrupted"):
                    return outcome
                await self.retire(agent)
                if (outcome.status, outcome.detail) != ("not_submitted", RESIDENT_UNAVAILABLE):
                    return outcome
            return outcome
        finally:
            self._turning.discard(agent)
            self._used[agent] = self._monotonic()

    async def _turn(
        self,
        agent: UUID,
        resident: HostClaudeResident,
        config: HostHarnessConfig,
        input: HarnessInput,
        draft: VisibleDraft | None,
        work: ProviderWorkSteps,
        steering: ProviderChatSteering | None,
    ) -> HostHarnessOutcome:
        try:
            return await resident.turn(
                input,
                tools=config.tools,
                drafts=ProviderReplyDrafts(config.harness, draft),
                work=work,
                steering=steering,
                observe_claude_rate_limit=config.observe_claude_rate_limit,
            )
        except asyncio.CancelledError:
            if resident.submitted:
                self._retire_soon(agent, resident)
            raise

    def interrupt(self, agent: UUID) -> bool:
        """End the agent's foreground turn in band and keep its CLI; False when none can take it."""
        resident = self._live.get(agent)
        if resident is None or not resident.interruptible or self._tasks is None:
            return False
        _ = self._tasks.create_task(self._interrupt(agent, resident))
        return True

    async def _interrupt(self, agent: UUID, resident: HostClaudeResident) -> None:
        seconds = self._policy.interrupt_seconds
        if await resident.interrupt(seconds):
            return
        detail = (
            f"The Claude Code CLI did not settle the interrupt within {seconds:g} s, "
            "so the host closed it"
        )
        logger.warning("{} (session {})", detail, resident.session_id)
        resident.interrupt_closes(detail)
        if self._live.get(agent) is resident:
            await self.retire(agent)

    async def _resident(
        self,
        agent: UUID,
        generation: int,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        draft: VisibleDraft | None,
    ) -> HostClaudeResident | HostHarnessOutcome:
        if (closing := self._closing.get(agent)) is not None:
            await asyncio.shield(closing)
        identity = _identity(config, live_reply=draft is not None)
        current = self._live.get(agent)
        if current is not None:
            if current.usable and (current.generation, current.session_id, current.identity) == (
                generation,
                resume,
                identity,
            ):
                return current
            await self.retire(agent)
        if self._tasks is None:
            raise RuntimeError("The Claude resident task group is not running")
        resident = claude_resident(
            config,
            self._clock,
            input.key,
            resume,
            generation=generation,
            identity=identity,
            live_reply=draft is not None,
            report=partial(self._report, agent, generation),
            ended=partial(self._retire_soon, agent),
        )
        if isinstance(resident, HostHarnessOutcome):
            return resident
        failure = await resident.open(self._tasks)
        if failure is not None:
            _ = await self._close(resident)
            return failure
        self._live[agent] = resident
        self._used[agent] = self._monotonic()
        logger.info(
            "Opened the resident Claude CLI {} for session {}", resident.pid, resident.session_id
        )
        await self.sweep()
        return resident

    async def _report(self, agent: UUID, generation: int, record: ClaudeHostRecord) -> None:
        key = OperationKey(f"claude-harness-turn:{record.session_id}:{record.start}")
        principal = OriginPrincipal(HARNESS_TURN_PRINCIPAL)
        await self._send(
            agent, generation, key, principal, HARNESS_TURN_KIND, record.model_dump_json()
        )

    async def _send(
        self,
        agent: UUID,
        generation: int,
        key: OperationKey,
        principal: OriginPrincipal,
        kind: str,
        content: str,
    ) -> None:
        try:
            await asyncio.to_thread(self._deliver, agent, generation, key, principal, kind, content)
        except (AgentFrozenError, NotCurrentHostError, OSError, SQLiteError, ValueError):
            logger.opt(exception=True).warning("Claude {} could not reach the inbox", kind)

    def _deliver(
        self,
        agent: UUID,
        generation: int,
        key: OperationKey,
        principal: OriginPrincipal,
        kind: str,
        content: str,
    ) -> None:
        harness = kind == HARNESS_TURN_KIND
        with self._writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable or state.placement.generation != generation:
                raise NotCurrentHostError("Claude resident input needs the current host")
            request = InboundRequest(
                agent=agent,
                routed_generation=generation,
                principal=principal,
                operation_key=key,
                kind=kind,
                content="" if harness else content,
                payload_json=content if harness else None,
            )
            receipt = sqlite_store.read_receipt(conn, agent, request.principal, key)
            decision = decide_inbound(receipt, request, host_generation=generation)
            if isinstance(decision, Insert):
                _ = sqlite_store.insert_inbound(
                    conn, request, generation=generation, digest=decision.digest
                )
        self._writes.waker.wake(agent)

    def _retire_soon(self, agent: UUID, resident: HostClaudeResident) -> None:
        """Close a resident from a callback or a cancelled turn, which cannot await the close."""
        if self._live.get(agent) is not resident or self._closes is None:
            return
        del self._live[agent]
        self._closing[agent] = self._closes.create_task(self._finish(agent, resident))

    async def retire(self, agent: UUID) -> None:
        resident, closes = self._live.pop(agent, None), self._closes
        if resident is not None and closes is None:
            await self._finish(agent, resident)
        elif resident is not None and closes is not None:
            self._closing[agent] = closes.create_task(self._finish(agent, resident))
        if (closing := self._closing.get(agent)) is not None:
            await asyncio.shield(closing)

    async def _finish(self, agent: UUID, resident: HostClaudeResident) -> None:
        try:
            await self._stop(agent, resident)
        except Exception:
            logger.opt(exception=True).warning(
                "Resident Claude session {} did not close cleanly", resident.session_id
            )
        finally:
            if self._closing.get(agent) is asyncio.current_task():
                del self._closing[agent]

    async def _stop(self, agent: UUID, resident: HostClaudeResident) -> None:
        stopped = resident.open_work()
        if not await self._close(resident):
            logger.warning("Resident Claude session {} left processes behind", resident.session_id)
        if stopped:
            content = background_stopped_text(stopped)
            digest = sha256(content.encode()).hexdigest()[:16]
            key = OperationKey(f"claude-stopped:{resident.session_id}:{digest}")
            principal = OriginPrincipal("system")
            await self._send(agent, resident.generation, key, principal, "chat", content)

    async def _close(self, resident: HostClaudeResident) -> bool:
        try:
            return await resident.close()
        except (OSError, RuntimeError, ValueError):
            logger.opt(exception=True).warning("Resident Claude session did not close cleanly")
            return True

    async def quiesce(self, agent: UUID) -> None:
        resident = self._live.get(agent)
        if resident is None:
            return
        try:
            with self._writes.local_turn_transaction(agent, write=False) as (_, state):
                current = state.writable and state.placement.generation == resident.generation
        except (NotCurrentHostError, OSError, SQLiteError):
            current = False
        if not current:
            await self.retire(agent)

    async def sweep(self) -> None:
        """Close what the policy no longer keeps: idle past the TTL, or over the size bound."""
        for agent in tuple(self._live):
            await self.quiesce(agent)
        now = self._monotonic()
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
            logger.info("Closing the resident Claude CLI of agent {}", agent)
            await self.retire(agent)

    def schedule_work(self, agent: UUID, generation: int) -> tuple[BackgroundItem, ...]:
        resident = self._live.get(agent)
        if resident is None or resident.generation != generation:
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
