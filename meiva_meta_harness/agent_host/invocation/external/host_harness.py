from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from uuid import UUID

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
    RateLimitObserved,
    SessionRecord,
    SessionStarted,
)
from base.lm.harness.antigravity import AgySession
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session import ResumeIdentityMismatchError
from base.paths import harness_sessions_dir
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.projected_turn import RecordScan
from meiva_meta_harness.agent_host.invocation.provider.context_window import (
    ContextUsageStore,
    ContextWindow,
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
from .input_context import (
    external_handoff_context,
    render_external_window,
)

# meiva:link base/lm/harness/docs/host-turn.md


@dataclass(slots=True)
class _SessionContext:
    session: ExternalSession
    config: HostHarnessConfig
    identity: str
    window: ContextWindow
    registration: ProcessSDKRegistration
    handoff: str | None
    history: tuple[str, ...]
    fresh: bool
    initial: bool = True
    prompted: set[str] = field(default_factory=set[str])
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
        open_codex: OpenCodexSession = open_host_codex_session,
    ) -> None:
        self._configs = dict(configs)
        self._writes = writes
        self._clock = clock
        self._timestamps = timestamps
        self._register_tools = register_tools
        self._input = ExternalInputComposer(writes, clock, timestamps, load_skills)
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
        resume, handoff, history = await asyncio.to_thread(
            self._resume_context, agent, first, config, binding
        )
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
            ContextWindow(resumed=resume is not None),
            registration,
            handoff,
            history,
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

    def _resume_context(
        self,
        agent: UUID,
        first: HarnessTurn | None,
        config: HostHarnessConfig,
        binding: SessionRecord | None,
    ) -> tuple[str | None, str | None, tuple[str, ...]]:
        with self._writes.local_turn_transaction(agent, write=False) as (conn, authority):
            if not authority.writable:
                raise ValueError("Agent is not active on this host")
            if first is None:
                if binding is not None:
                    return binding.session_id, None, ()
                previous = latest_projected_turn(conn, harness=config.harness.value)
                if previous is None:
                    raise ValueError("There is no provider session to compact")
                return previous.result.session_id, None, ()
        resume, handoff, history = self._prepare_resume(first, config)
        if binding is not None and (
            first.previous is None or first.previous.result.harness == config.harness.value
        ):
            return binding.session_id, None, history if resume == binding.session_id else ()
        return resume, handoff, history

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
        initial = context.initial
        fresh = initial and context.fresh
        entry = await self._input.prepare(
            turn,
            config,
            context.handoff if initial else None,
            fresh_session=fresh,
            history=context.history if initial else (),
            prompted=context.prompted,
        )
        window = WindowRequest(
            partial(
                render_external_window,
                turn,
                config,
                host_name=self._writes.node.local_node,
                clock=self._clock,
                inputs=TimestampPolicy.off()
                if self._timestamps is None
                else self._timestamps.policy(),
            ),
            prefilled=fresh,
        )

        async def read_compaction() -> int | None:
            return await asyncio.to_thread(context.compaction_boundary)

        entry = await context.window.prepare(entry, window, read_compaction=read_compaction)
        if isinstance(context.session, AgySession):
            entry = agy_sdk_input(entry, config.tools, display_to_user=config.display_to_user)
        return entry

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
            await context.window.observe(event)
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

    def _prepare_resume(
        self, request: HarnessTurn, config: HostHarnessConfig
    ) -> tuple[str | None, str | None, tuple[str, ...]]:
        previous, handoff = request.previous, config.external_handoff
        if previous is None:
            if handoff is not None:
                raise ValueError("The external handoff has no completed source turn")
            return None, None, ()
        result = previous.result
        provider_home = config.record_provider_home(result.harness)
        if provider_home is None:
            raise ValueError("The confirmed provider session belongs to a different harness")
        if result.harness == config.harness.value:
            reply = previous.reply
            return result.session_id, None, () if reply is None else (reply,)
        receipt = request.inbound.receipt
        if (
            handoff is None
            or not handoff.matches_result(result)
            or receipt.inbox_id <= handoff.inbox_id
        ):
            raise ValueError("The input is outside the external handoff boundary")
        return None, None if request.opening_notes else external_handoff_context(handoff), ()

    def _record_keys(self, agent: UUID) -> tuple[str, ...]:
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            return record_input_keys(conn)


def _record_source(config: HostHarnessConfig) -> ExternalRecordSource:
    harness = config.harness.value
    if harness not in ("claude_code", "codex", "antigravity"):
        raise ValueError(f"Unsupported external record harness: {harness}")
    return ExternalRecordSource(harness, config.provider_home, config.workspace)
