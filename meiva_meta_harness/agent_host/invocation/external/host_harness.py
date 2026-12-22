from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import UUID

import httpx

from base.agents.messages.timestamp_policy import TimestampPolicy, TimestampSource
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.lm.harness import (
    ArpEvent,
    ContextCompacted,
    ContextUsage,
    FileSessionRegistry,
    HarnessInput,
    HarnessSession,
    InputInContext,
    InputLost,
    InputRejected,
    RateLimitObserved,
    SessionRecord,
    SessionStarted,
)
from base.lm.harness.antigravity import AgySession
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session import ResumeIdentityMismatchError
from base.paths import harness_sessions_dir
from meiva_meta_harness.agent_host.invocation.composer.recall import InputRecall
from meiva_meta_harness.agent_host.invocation.composer.recall_record import (
    NOTHING_OFFERED,
    RecallOffer,
    RecallRecords,
)
from meiva_meta_harness.agent_host.invocation.composer.standing import window_note
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.projected_turn import RecordScan
from meiva_meta_harness.agent_host.invocation.provider.context_window import (
    ContextUsageStore,
    ContextWindow,
    RefreshPoint,
    WindowRequest,
)
from meiva_meta_harness.agent_host.invocation.provider.record_analysis import RecordAnalysisBatch
from meiva_meta_harness.agent_host.invocation.provider.sdk_tools import (
    HostToolLaunch,
    ProcessSDKRegistration,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import (
    HostHarnessConfig,
    validate_directories,
)
from meiva_meta_harness.agent_host.invocation.provider.session_open import (
    ExternalSession,
    OpenCodexSession,
    agy_sdk_input,
    open_host_agy_session,
    open_host_claude_session,
    open_host_codex_session,
    opened_identity,
)
from meiva_meta_harness.agent_host.invocation.provider.window_record import WindowRecord
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
    record_input_keys,
)

from .harness_process import HarnessProcessRecord
from .host_commands import SkillLoader
from .host_input import ExternalInputComposer
from .host_projection import (
    ExternalRecordSource,
    external_record_signature,
    scan_external_record,
)

# meiva:link base/lm/harness/docs/host-turn.md


_REFRESH_AT = {
    Harness.CLAUDE_CODE: RefreshPoint.TOOL_CALL,
    Harness.CODEX: RefreshPoint.COMPACTION,
    Harness.ANTIGRAVITY: RefreshPoint.NEXT_INPUT,
}


@dataclass(slots=True)
class _SessionContext:
    session: ExternalSession
    config: HostHarnessConfig
    identity: str
    window: ContextWindow
    registration: ProcessSDKRegistration
    fresh: bool
    initial: bool = True
    # Recall offers of inputs the harness has not accepted yet, by input key.
    offers: dict[str, RecallOffer] = field(default_factory=dict[str, RecallOffer])
    record: WindowRecord = field(default_factory=WindowRecord)

    def compaction_boundary(self) -> int | None:
        home = self.config.provider_home
        match self.config.harness:
            case Harness.CLAUDE_CODE:
                return self.record.claude_pending(home, self.config.workspace, self.identity)
            case Harness.CODEX:
                return self.record.codex_pending(home, self.identity)
            case Harness.ANTIGRAVITY:
                return self.record.agy_pending(home, self.identity)
            case _:
                raise ValueError(f"Unsupported external harness: {self.config.harness}")


class HostHarnessAdapter:
    """External CLI configuration, input composition and durable record access for MMH."""

    def __init__(
        self,
        configs: Mapping[UUID, HostHarnessConfig],
        writes: HostLocalWrites,
        *,
        clock: Clock,
        register_tools: Callable[[UUID, HostHarnessConfig], HostToolLaunch] | None = None,
        load_skills: SkillLoader | None = None,
        timestamps: TimestampSource | None = None,
        context_usage: ContextUsageStore | None = None,
        recall_records: RecallRecords | None = None,
        recall_transport: httpx.AsyncBaseTransport | None = None,
        open_codex: OpenCodexSession = open_host_codex_session,
    ) -> None:
        self._configs = dict(configs)
        self._writes = writes
        self._clock = clock
        self._timestamps = timestamps
        self._register_tools = register_tools
        self._input = ExternalInputComposer(writes, clock, timestamps, load_skills)
        self._recall = InputRecall(writes, recall_transport)
        self._recall_records = recall_records or RecallRecords()
        self._open_codex = open_codex
        self._context_usage = context_usage or ContextUsageStore()
        self._processes = HarnessProcessRecord(writes)
        # UUID integers keep the registry key stable even when an agent has no numeric alias.
        self._registry = FileSessionRegistry(harness_sessions_dir(home=writes.node.host_db.parent))
        self._contexts: dict[HarnessSession, _SessionContext] = {}

    def register_birth(self, agent: UUID, config: HostHarnessConfig) -> None:
        if agent in self._configs:
            raise ValueError("A live birth requires a newly configured Agent and provider session")
        self._configs[agent] = config

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        config = self._configs[agent]
        validate_directories(config)
        binding = await asyncio.to_thread(self._resumable_binding, agent, config)
        resume = await asyncio.to_thread(self._resume_identity, agent, first, config, binding)
        if config.harness is Harness.ANTIGRAVITY:
            await self.reap_process(agent)
        if self._register_tools is not None:
            config = replace(config, tools=self._register_tools(agent, config))
        registration = ProcessSDKRegistration()

        async def own_agy_process(pid: int) -> None:
            await asyncio.to_thread(self._processes.install, agent, pid)
            registration.follow(config.tools, pid)

        session, expected = self._new_session(
            config, resume, first, own_agy_process=own_agy_process
        )
        try:
            await session.start(resume=resume)
            identity = opened_identity(session, expected)
            if config.harness is not Harness.ANTIGRAVITY:
                registration.follow(config.tools, session.cli_pid)
            await asyncio.to_thread(self._bind_session, agent, config, identity, binding, resume)
        except BaseException:
            try:
                await session.close(reason="session startup failed")
            finally:
                registration.close()
                if isinstance(session, AgySession):
                    await self.reap_process(agent)
            raise
        self._context_usage.clear(agent)
        self._contexts[session] = _SessionContext(
            session,
            config,
            identity,
            ContextWindow(resumed=resume is not None, refresh_at=_REFRESH_AT[config.harness]),
            registration,
            resume is None,
        )
        return session

    def _read_binding(
        self, agent: UUID, harness: str, workspace: Path | None
    ) -> SessionRecord | None:
        record = self._registry.load(agent.int, harness=harness)
        if record is not None and (
            record.agent_id != agent.int
            or record.harness != harness
            or record.cwd != str(workspace)
            or str(UUID(record.session_id)) != record.session_id
        ):
            raise ValueError("The provider session binding does not match the Agent")
        return record

    # meiva:note
    # A binding is written when the session opens, before the first input. The provider records a
    # conversation only once it has an input (`claude` and `codex` then refuse to resume the id), so
    # a Host that stops in between leaves a binding that names nothing; the next open starts fresh.
    # meiva:link meiva_meta_harness/docs/agents/harness/availability.md
    def _resumable_binding(self, agent: UUID, config: HostHarnessConfig) -> SessionRecord | None:
        binding = self._read_binding(agent, config.harness.value, config.workspace)
        if binding is None:
            return None
        signature = external_record_signature(_record_source(config), binding.session_id)
        return None if signature is None else binding

    def bound_sessions(self, agent: UUID, source: ExternalRecordSource) -> tuple[str, ...]:
        binding = self._read_binding(agent, source.harness, source.workspace)
        return () if binding is None else (binding.session_id,)

    def _resume_identity(
        self,
        agent: UUID,
        first: HarnessTurn | None,
        config: HostHarnessConfig,
        binding: SessionRecord | None,
    ) -> str | None:
        with self._writes.local_turn_transaction(agent, write=False) as (conn, authority):
            if not authority.writable:
                raise ValueError("Agent is not active on this host")
            if first is None:
                if binding is not None:
                    return binding.session_id
                previous = latest_projected_turn(conn, harness=config.harness.value)
                if previous is None:
                    raise ValueError("There is no provider session to compact")
                return previous.result.session_id
        resume = _previous_session(first, config)
        if binding is not None and (
            first.previous is None or first.previous.result.harness == config.harness.value
        ):
            return binding.session_id
        return resume

    def _bind_session(
        self,
        agent: UUID,
        config: HostHarnessConfig,
        identity: str,
        previous: SessionRecord | None,
        resume: str | None,
    ) -> None:
        now = self._clock.now().isoformat()
        if previous is not None and previous.session_id != identity:
            previous = None
        with self._writes.local_turn_transaction(agent, write=False) as (_conn, authority):
            if not authority.writable:
                raise ValueError("Agent is not active on this host")
            self._registry.save(
                SessionRecord(
                    agent_id=agent.int,
                    session_id=identity,
                    cwd=str(config.workspace),
                    model=config.model or "",
                    harness=config.harness.value,
                    created_at=previous.created_at if previous is not None else now,
                    updated_at=now,
                    resumes=(previous.resumes if previous is not None else 0)
                    + int(resume is not None),
                )
            )

    def _new_session(
        self,
        config: HostHarnessConfig,
        resume: str | None,
        first: HarnessTurn | None,
        *,
        own_agy_process: Callable[[int], Awaitable[None]],
    ) -> tuple[ExternalSession, str | None]:
        live_reply = config.display_to_user
        match config.harness:
            case Harness.CLAUDE_CODE:
                expected = resume
                if resume is None:
                    if first is None:
                        raise ValueError("A fresh Claude session requires an opening input")
                    expected = key_uuid(f"host-session:{first.key}")
                    path = project_record_path(config.provider_home, config.workspace, expected)
                    if path.exists() or path.is_symlink():
                        raise ValueError("The fresh Claude session already has a record")
                return open_host_claude_session(
                    config,
                    self._clock,
                    fresh=expected if resume is None else None,
                    live_reply=live_reply,
                ), expected
            case Harness.CODEX:
                return self._open_codex(config, self._clock, live_reply=live_reply), resume
            case Harness.ANTIGRAVITY:
                return open_host_agy_session(
                    config, self._clock, on_process=own_agy_process
                ), resume
            case _:
                raise ValueError(f"Unsupported external harness: {config.harness}")

    def session_identity(self, session: HarnessSession) -> str:
        return self._contexts[session].identity

    async def close_session(
        self, agent: UUID, session: HarnessSession, *, reason: str = "closed"
    ) -> None:
        context = self._contexts[session]
        try:
            await session.close(reason=reason)
            if isinstance(context.session, AgySession):
                await self.reap_process(agent)
        finally:
            context.registration.close()

    def forget_session(self, session: HarnessSession) -> None:
        """Release preparation state after the event reader has drained and projected EOF."""
        del self._contexts[session]

    async def reap_process(self, agent: UUID) -> None:
        await asyncio.to_thread(self._processes.reap, agent)

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, turn: HarnessTurn
    ) -> HarnessInput:
        if agent != turn.agent:
            raise ValueError("The input targets a different Agent")
        context = self._contexts[session]
        config = context.config
        fresh = context.initial and context.fresh
        inputs = TimestampPolicy.off() if self._timestamps is None else self._timestamps.policy()

        async def read_compaction() -> int | None:
            return await asyncio.to_thread(context.compaction_boundary)

        async def render_window(revision: int) -> str:
            return await window_note(
                turn,
                config,
                revision,
                node=self._writes.node.local_node,
                now=self._clock.now(),
                inputs=inputs,
            )

        boundary = await context.window.check(read_compaction)
        offer = await self._recall.offer(
            turn, config, self._seen(agent, context), now=self._clock.now(), inputs=inputs
        )
        entry = await self._input.prepare(turn, config, fresh_session=fresh, recalled=offer.notes)
        entry = await context.window.prepare(
            entry,
            WindowRequest(render_window, prefilled=fresh),
            boundary=boundary,
            read_compaction=read_compaction,
        )
        context.offers[entry.key] = offer
        if isinstance(context.session, AgySession):
            entry = agy_sdk_input(entry, config.tools, display_to_user=config.display_to_user)
        return entry

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        context = self._contexts[session]
        context.window.withdraw(key)
        _ = context.offers.pop(key, None)

    def _seen(self, agent: UUID, context: _SessionContext) -> RecallOffer:
        """What Recall must leave out: nothing for an input that opens a new window."""
        if context.window.due:
            return NOTHING_OFFERED
        seen = self._recall_records.seen(agent)
        for offer in context.offers.values():
            seen |= offer
        return seen

    async def observe_event(
        self,
        agent: UUID,
        session: HarnessSession,
        event: ArpEvent,
    ) -> None:
        context = self._contexts[session]
        if isinstance(event, SessionStarted) and event.session_id != context.identity:
            raise ResumeIdentityMismatchError("Provider reported an unexpected session")
        if isinstance(event, ContextUsage):
            self._context_usage.record(agent, event)
        if isinstance(event, InputInContext):
            context.initial = False
        if not (isinstance(event, ContextCompacted) and isinstance(session, AgySession)):
            delivered = context.window.delivered
            await context.window.observe(event, session.steer)
            if context.window.delivered != delivered:
                self._recall_records.clear(agent)
        if isinstance(event, InputInContext | InputLost | InputRejected):
            offer = context.offers.pop(event.key, None)
            if offer is not None and isinstance(event, InputInContext):
                self._recall_records.add(agent, offer)
        if (
            isinstance(event, RateLimitObserved)
            and event.session_id == context.identity
            and context.config.observe_claude_rate_limit is not None
        ):
            await context.config.observe_claude_rate_limit(event)

    async def scan(
        self,
        agent: UUID,
        session_id: str,
        *,
        writer_alive: bool,
        analyses: RecordAnalysisBatch | None = None,
    ) -> RecordScan:
        config = self._configs[agent]
        source = _record_source(config)
        keys = await asyncio.to_thread(self._record_keys, agent)
        return await asyncio.to_thread(
            scan_external_record,
            source,
            session_id,
            keys,
            now=self._clock.now(),
            writer_alive=writer_alive,
            analyses=analyses,
        )

    @property
    def context_usage_store(self) -> ContextUsageStore:
        return self._context_usage

    def _record_keys(self, agent: UUID) -> tuple[str, ...]:
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            return record_input_keys(conn)


def _previous_session(request: HarnessTurn, config: HostHarnessConfig) -> str | None:
    previous = request.previous
    if previous is None:
        return None
    if previous.result.harness != config.harness.value:
        raise ValueError("The confirmed provider session belongs to a different harness")
    return previous.result.session_id


def _record_source(config: HostHarnessConfig) -> ExternalRecordSource:
    harness = config.harness.value
    if harness not in ("claude_code", "codex", "antigravity"):
        raise ValueError(f"Unsupported external record harness: {harness}")
    return ExternalRecordSource(harness, config.provider_home, config.workspace)
