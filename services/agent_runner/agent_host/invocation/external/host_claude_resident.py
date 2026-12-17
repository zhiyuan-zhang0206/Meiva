from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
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
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.session import BackgroundItem
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.provider.claude_resident import (
    RESIDENT_UNAVAILABLE,
    BackgroundReport,
    HostClaudeResident,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    HostHarnessOutcome,
    KeepClaude,
    ProviderChatSteering,
)
from services.agent_runner.agent_host.invocation.provider.reply_stream import (
    ProviderReplyDrafts,
    VisibleDraft,
)
from services.agent_runner.agent_host.invocation.provider.sdk_tools import ProcessSDKRegistration
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps

# meiva:link base/lm/harness/claude/docs/background-tasks.md

# meiva:note
# Long enough for a sub-agent that builds, tests and opens a pull request; a session still running
# background work after it is closed, which stops that work, so a stuck task cannot hold a CLI forever.
RESIDENT_MAX_SECONDS = 6 * 3600.0

type ColdTurn = Callable[[KeepClaude | None], Awaitable[HostHarnessOutcome]]


def background_input_text(text: str) -> str:
    said = text or "(That turn produced no text.)"
    return (
        "Background work you started in this session has finished. Your session already read the "
        "report and answered it in a turn of its own that nobody else saw:\n\n"
        f"{said}\n\n"
        "If the user should know the outcome, tell them now; otherwise continue the work it unblocks."
    )


def background_stopped_text(items: tuple[BackgroundItem, ...]) -> str:
    listed = "\n".join(f"- {item.description}" for item in items)
    return (
        "The host closed the Claude Code process of this session (a host restart or deploy, the "
        "six-hour limit, a new session taking its place, or the CLI exiting), and that stopped the "
        "background work it "
        f"still ran:\n\n{listed}\n\n"
        "Nothing will report back from that work. Check its state yourself, tell the user if it "
        "matters, and start again whatever is still needed."
    )


class HostClaudeResidents:
    """Claude sessions this host keeps open between turns because the CLI still runs work."""

    def __init__(
        self, writes: HostLocalWrites, *, max_seconds: float = RESIDENT_MAX_SECONDS
    ) -> None:
        self._writes, self._max_seconds = writes, max_seconds
        self._live: dict[UUID, HostClaudeResident] = {}
        self._tasks: asyncio.TaskGroup | None = None

    def bind(self, tasks: asyncio.TaskGroup | None) -> None:
        self._tasks = tasks

    async def run(
        self,
        agent: UUID,
        generation: int,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        cold: ColdTurn,
        *,
        draft: VisibleDraft | None,
        work: ProviderWorkSteps,
        steering: ProviderChatSteering | None,
    ) -> HostHarnessOutcome:
        resident = self._live.get(agent)
        if resident is not None:
            if resident.usable and (resident.generation, resident.session_id) == (
                generation,
                resume,
            ):
                outcome = await resident.turn(
                    input,
                    tools=config.tools,
                    drafts=ProviderReplyDrafts(config.harness, draft),
                    work=work,
                    steering=steering,
                    observe_claude_rate_limit=config.observe_claude_rate_limit,
                )
                if (outcome.status, outcome.detail) != ("not_submitted", RESIDENT_UNAVAILABLE):
                    return outcome
            await self.retire(agent)
        keep = None if self._tasks is None else partial(self._keep, agent, generation, config)
        return await cold(keep)

    def _keep(
        self,
        agent: UUID,
        generation: int,
        config: HostHarnessConfig,
        session: ClaudeSession,
        sid: str,
        registration: ProcessSDKRegistration,
    ) -> bool:
        if self._tasks is None or agent in self._live:
            return False
        resident = HostClaudeResident(
            session,
            session_id=sid,
            generation=generation,
            provider_home=config.provider_home,
            workspace=config.workspace,
            registration=registration,
            report=partial(self._report, agent, generation),
            retire=partial(self._retire_own, agent),
            max_seconds=self._max_seconds,
        )
        try:
            resident.start(self._tasks)
        except RuntimeError:
            logger.opt(exception=True).warning("Claude session {} could not stay open", sid)
            return False
        self._live[agent] = resident
        logger.info("Kept Claude session {} open for its background work", sid)
        return True

    async def _report(self, agent: UUID, generation: int, report: BackgroundReport) -> None:
        content = background_input_text(report.text)
        digest = sha256(content.encode()).hexdigest()[:16]
        key = OperationKey(f"claude-background:{report.session_id}:{report.record_end}:{digest}")
        await self._send(agent, generation, key, content)

    async def _send(self, agent: UUID, generation: int, key: OperationKey, content: str) -> None:
        try:
            await asyncio.to_thread(self._deliver, agent, generation, key, content)
        except (AgentFrozenError, NotCurrentHostError, OSError, SQLiteError, ValueError):
            logger.opt(exception=True).warning("Claude background note could not reach the inbox")

    def _deliver(self, agent: UUID, generation: int, key: OperationKey, content: str) -> None:
        with self._writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable or state.placement.generation != generation:
                raise NotCurrentHostError("Claude background reply needs the current owner")
            request = InboundRequest(
                agent=agent,
                routed_generation=generation,
                principal=OriginPrincipal("system"),
                operation_key=key,
                kind="chat",
                content=content,
            )
            receipt = sqlite_store.read_receipt(conn, agent, request.principal, key)
            decision = decide_inbound(receipt, request, host_generation=generation)
            if isinstance(decision, Insert):
                _ = sqlite_store.insert_inbound(
                    conn, request, generation=generation, digest=decision.digest
                )
        self._writes.waker.wake(agent)

    async def retire(self, agent: UUID) -> None:
        resident = self._live.pop(agent, None)
        if resident is None:
            return
        stopped = resident.open_work()
        try:
            isolated = await resident.close()
        except (OSError, RuntimeError, ValueError):
            logger.opt(exception=True).warning("Resident Claude session did not close cleanly")
            isolated = True
        if not isolated:
            logger.warning("Resident Claude session {} left processes behind", resident.session_id)
        if stopped:
            content = background_stopped_text(stopped)
            digest = sha256(content.encode()).hexdigest()[:16]
            key = OperationKey(f"claude-stopped:{resident.session_id}:{digest}")
            await self._send(agent, resident.generation, key, content)

    async def _retire_own(self, agent: UUID, resident: HostClaudeResident) -> None:
        if self._live.get(agent) is resident:
            await self.retire(agent)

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

    def schedule_work(self, agent: UUID, generation: int) -> tuple[BackgroundItem, ...]:
        resident = self._live.get(agent)
        if resident is None or resident.generation != generation:
            return ()
        return resident.schedule_work()

    async def close(self) -> None:
        for agent in tuple(self._live):
            await self.retire(agent)
