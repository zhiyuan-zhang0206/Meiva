from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import UUID, uuid5

from base.agents.inbox.host_write import NotCurrentHostError
from base.lm.harness import ContextUsage, HarnessCompactError, HarnessInput
from base.lm.harness.base_session import SessionClock
from base.lm.harness.delivery import InputPreparation
from base.lm.harness.session import BackgroundItem
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnNotSubmittedError,
)
from services.agent_runner.agent_host.invocation.provider.agy_background_record import (
    AgyBackgroundRecord,
)
from services.agent_runner.agent_host.invocation.provider.context_window import (
    ContextUsageStore,
    WindowRequest,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostAgyResident,
    HostHarnessConfig,
    HostHarnessOutcome,
    ProviderChatSteering,
)
from services.agent_runner.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps
from services.agent_runner.agent_host.invocation.settlement.recovery import stage_stop_note

from .host_agy_writer import HostAgyWriter
from .host_record import agy_turn_result
from .host_residents import CliTurnObserver
from .resident_policy import ResidentPolicy, ResidentState, evictions

# meiva:link base/lm/harness/docs/background-work.md


@dataclass(frozen=True, slots=True)
class _Resident:
    writer: UUID
    process: HostAgyResident


# meiva:note
# Each Antigravity agent's one ACP process on this host and when the host closes it, by the same
# policy as a Claude CLI or a Codex app-server (`HostResidents`): idle past the TTL with no turn and
# no work, a lost writer, a host shutdown. A stop request goes in band (`session/cancel`). What a
# stop ends goes into one System Note: the cancelled turn's settlement writes it (`stopped_work`),
# any other close writes it here. The process also holds the agent's provider writer, reserved
# before it opens and released once its close is confirmed.
class HostAgyResidents:
    def __init__(
        self,
        writes: HostLocalWrites,
        clock: SessionClock,
        writer: HostAgyWriter,
        record_writer: Callable[[UUID, int | None], None],
        *,
        policy: ResidentPolicy | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        context_usage: ContextUsageStore | None = None,
    ) -> None:
        self._writes, self._clock, self._writer = writes, clock, writer
        # Told of each turn Antigravity ran by itself once it is on the timeline.
        self.on_cli_turn: CliTurnObserver | None = None
        self._record_writer = record_writer
        self._policy = policy or ResidentPolicy()
        self._monotonic = monotonic
        self._live: dict[UUID, _Resident] = {}
        self._used: dict[UUID, float] = {}
        self._stopped: dict[UUID, tuple[str, ...]] = {}
        # Agents whose cancelled turn writes the stop's note, so their next close does not.
        self._noted: set[UUID] = set()
        self._tasks: asyncio.TaskGroup | None = None
        self._context_usage = context_usage or ContextUsageStore()

    def bind(self, tasks: asyncio.TaskGroup | None) -> None:
        self._tasks = tasks

    def __contains__(self, agent: UUID) -> bool:
        return agent in self._live

    async def run(
        self,
        request: HostTurnInput,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        *,
        drafts: ProviderReplyDrafts | None,
        work: ProviderWorkSteps,
        steering: ProviderChatSteering | None,
        prepare_input: InputPreparation | None = None,
        window: WindowRequest | None = None,
    ) -> HostHarnessOutcome:
        agent = request.inbound.receipt.agent
        resident = self._live.get(agent) or await self._open(request, config, resume)
        try:
            pid = await resident.process.open()
            await asyncio.to_thread(self._record_writer, agent, pid)
            if not await asyncio.to_thread(self._writer.writable, agent, resident.writer):
                raise HostTurnNotSubmittedError("Agent cannot submit to the resident provider")
            result = await resident.process.turn(
                input,
                tools=config.tools,
                drafts=drafts,
                work=work,
                steering=steering,
                prepare_input=prepare_input,
                window=window,
            )
        except asyncio.CancelledError:
            if resident.process.submitted:
                self._noted.add(agent)
                lost = tuple(item.description for item in resident.process.open_work())
                if lost:
                    self._stopped[agent] = lost
            raise
        finally:
            self._used[agent] = self._monotonic()
        if result.status in ("not_submitted", "auth_failed", "resume_mismatch"):
            _ = await self.retire(agent)
        return result

    async def _open(
        self, request: HostTurnInput, config: HostHarnessConfig, resume: str | None
    ) -> _Resident:
        agent = request.inbound.receipt.agent
        if self._tasks is None:
            raise RuntimeError("Antigravity provider task group is not running")
        writer = uuid5(agent, request.inbound.receipt.inbox_operation_id)

        async def publish(proof: AgyBackgroundRecord) -> None:
            self._used[agent] = self._monotonic()
            proof = proof.model_copy(update={"reply_mode": "prefix"})
            await self._report(agent, writer, config.provider_home, proof)

        process = HostAgyResident(
            config,
            resume,
            self._clock,
            publish,
            self._tasks,
            on_context_usage=partial(self._context_usage.record, agent),
        )
        await self._reserve_writer(agent, writer)
        resident = self._live[agent] = _Resident(writer, process)
        self._used[agent] = self._monotonic()
        return resident

    async def _reserve_writer(self, agent: UUID, writer: UUID) -> None:
        async with asyncio.TaskGroup() as tasks:
            reservation = tasks.create_task(asyncio.to_thread(self._writer.reserve, agent, writer))
            try:
                await asyncio.shield(reservation)
            except asyncio.CancelledError:
                await reservation
                await asyncio.to_thread(self._writer.retired, agent, writer)
                raise

    def interrupt(self, agent: UUID) -> bool:
        """End the agent's foreground turn in band and keep its process; False if none can."""
        resident = self._live.get(agent)
        if resident is None or not resident.process.interruptible or self._tasks is None:
            return False
        _ = self._tasks.create_task(self._interrupt(agent, resident))
        return True

    async def _interrupt(self, agent: UUID, resident: _Resident) -> None:
        seconds = self._policy.interrupt_seconds
        if await resident.process.interrupt(seconds):
            return
        detail = (
            f"Antigravity did not settle the interrupt within {seconds:g} s, so the host closed it"
        )
        logger.warning(detail)
        resident.process.interrupt_closes(detail)
        if self._live.get(agent) is resident:
            _ = await self.retire(agent)

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        """Take the background work a stop ended under the agent's turn, for that turn's note."""
        return self._stopped.pop(agent, ())

    def context_usage(self, agent: UUID) -> ContextUsage | None:
        return self._context_usage.get(agent)

    async def compact(
        self, request: HostTurnInput, config: HostHarnessConfig, resume: str | None
    ) -> str:
        agent = request.inbound.receipt.agent
        resident = self._live.get(agent) or await self._open(request, config, resume)
        pid = await resident.process.open()
        await asyncio.to_thread(self._record_writer, agent, pid)
        if not await asyncio.to_thread(self._writer.writable, agent, resident.writer):
            raise HarnessCompactError("Agent cannot compact an unavailable resident provider")
        try:
            return await resident.process.compact()
        finally:
            self._used[agent] = self._monotonic()

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        resident = self._live.get(agent)
        if resident is None:
            return ()
        now = self._clock.now().timestamp()
        return tuple(item for item in resident.process.schedule_work() if item.pending_at(now))

    async def quiesce(self, agent: UUID) -> None:
        """Close a process whose writer is gone, unless its background work still runs."""
        resident = self._live.get(agent)
        if resident is None or resident.process.has_background_work:
            return
        if not await asyncio.to_thread(self._writer.writable, agent, resident.writer):
            _ = await self.retire(agent)

    async def sweep(self) -> None:
        """Close what the policy no longer keeps: an idle process past the TTL."""
        for agent in tuple(self._live):
            await self.quiesce(agent)
        now = self._monotonic()
        states = tuple(
            ResidentState(
                agent,
                self._used.get(agent, now),
                in_turn=resident.process.in_turn,
                holds_work=resident.process.has_background_work,
            )
            for agent, resident in self._live.items()
        )
        for agent in evictions(states, self._policy, now=now):
            logger.info("Closing the idle resident Antigravity process of agent {}", agent)
            _ = await self.retire(agent)

    async def retire(self, agent: UUID) -> bool:
        """Close the agent's process; True when no resident writer may survive."""
        resident = self._live.pop(agent, None)
        if resident is None:
            return True
        noted = agent in self._noted
        self._noted.discard(agent)
        lost = () if noted else tuple(item.description for item in resident.process.open_work())
        isolated = await resident.process.close()
        if isolated:
            await asyncio.to_thread(self._writer.retired, agent, resident.writer)
        else:
            logger.warning("Antigravity provider writer isolation could not be confirmed")
        if lost:
            await self._note_stop(agent, resident, lost)
        return isolated

    async def _report(
        self, agent: UUID, writer: UUID, home: Path, proof: AgyBackgroundRecord
    ) -> None:
        try:
            result = await asyncio.to_thread(agy_turn_result, home, proof)
            after = await asyncio.to_thread(self._writer.record_turn, agent, writer, result)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            logger.opt(exception=True).warning("Antigravity turn of its own could not be recorded")
            return
        if after is None or self.on_cli_turn is None:
            return
        try:
            await asyncio.to_thread(self.on_cli_turn, agent, after, ())
        except Exception:
            logger.opt(exception=True).warning("A CLI turn observer failed")

    async def _note_stop(self, agent: UUID, resident: _Resident, lost: tuple[str, ...]) -> None:
        digest = sha256("\n".join(lost).encode()).hexdigest()[:16]
        key = f"antigravity-stopped:{resident.writer}:{digest}"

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

    async def close(self) -> None:
        for agent in tuple(self._live):
            try:
                _ = await self.retire(agent)
            except (OSError, ValueError, RuntimeError):
                logger.opt(exception=True).warning("Could not retire Antigravity provider writer")
