from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import UUID

from base.agents.messages.timestamp_policy import TimestampSource
from base.api_contracts.agent_contract import Harness, harness_adapter_facts
from base.clock import Clock
from base.lm.harness import (
    ArpEvent,
    ContextCompacted,
    ContextUsage,
    FileSessionRegistry,
    HarnessInput,
    HarnessSession,
    RateLimitObserved,
    SessionRecord,
    SessionStarted,
)
from base.lm.harness.antigravity import AgySession
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session import ResumeIdentityMismatchError
from base.lm.harness.session.failure import HarnessConfigurationError, HarnessStartError
from base.paths import harness_sessions_dir
from meiva_meta_harness.agent_host.invocation.composer.input_context import (
    InputContext,
    SessionContext,
)
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.projected_turn import RecordScan
from meiva_meta_harness.agent_host.invocation.provider.context_window import (
    ContextUsageStore,
    ContextWindow,
    RefreshPoint,
)
from meiva_meta_harness.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
)
from meiva_meta_harness.agent_host.invocation.provider.records.window_record import WindowRecord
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
    agy_sdk_note,
    open_host_agy_session,
    open_host_claude_session,
    open_host_codex_session,
    opened_identity,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
    record_input_keys,
)

from .cli_files import FileIdentity, running_binary
from .host_commands import SkillLoader
from .host_input import ExternalInputComposer, led_input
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
class _OpenSession:
    session: ExternalSession
    config: HostHarnessConfig
    identity: str
    given: SessionContext
    registration: ProcessSDKRegistration
    # The files whose replacement breaks this process.
    cli_files: tuple[FileIdentity, ...]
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
        input_context: InputContext,
        register_tools: Callable[[UUID, HostHarnessConfig], HostToolLaunch] | None = None,
        load_skills: SkillLoader | None = None,
        timestamps: TimestampSource | None = None,
        context_usage: ContextUsageStore | None = None,
        open_codex: OpenCodexSession = open_host_codex_session,
    ) -> None:
        self._configs = dict(configs)
        self._writes = writes
        self._clock = clock
        self._register_tools = register_tools
        self._input = ExternalInputComposer(writes, clock, timestamps, load_skills)
        self.input_context = input_context
        self._open_codex = open_codex
        self._context_usage = context_usage or ContextUsageStore()
        # UUID integers keep the registry key stable even when an agent has no numeric alias.
        self._registry = FileSessionRegistry(harness_sessions_dir(home=writes.node.host_db.parent))
        self._contexts: dict[HarnessSession, _OpenSession] = {}

    def register_birth(self, agent: UUID, config: HostHarnessConfig) -> None:
        if agent in self._configs:
            raise ValueError("A live birth requires a newly configured Agent and provider session")
        self._configs[agent] = config

    def forget(self, agent: UUID) -> None:
        _ = self._configs.pop(agent, None)

    async def _prepare_fork(
        self,
        config: HostHarnessConfig,
        binding: SessionRecord | None,
        resume: str | None,
        first: HarnessTurn | None,
    ) -> str | None:
        if binding is not None and config.fork_from_session_id is not None:
            await asyncio.to_thread(_cleanup_claude_fork_stage, config)
        fork_from = (
            config.fork_from_session_id
            if binding is None and resume is None and first is not None
            else None
        )
        if fork_from is not None and config.harness is Harness.CLAUDE_CODE:
            await asyncio.to_thread(_stage_claude_fork_transcript, config, fork_from)
        return fork_from

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        config = self._configs[agent]
        validate_directories(config)
        binding = await asyncio.to_thread(self._resumable_binding, agent, config)
        resume = await asyncio.to_thread(self._resume_identity, agent, first, config, binding)
        fork_from = await self._prepare_fork(config, binding, resume, first)
        if self._register_tools is not None:
            tools = await asyncio.to_thread(self._register_tools, agent, config)
            config = replace(config, tools=tools)
        registration = ProcessSDKRegistration()
        breaks = not harness_adapter_facts(config.harness).survives_cli_replacement
        # Read before the start: an update during the start then counts as one after it.
        launcher = await asyncio.to_thread(FileIdentity.of, config.executable) if breaks else None

        async def own_agy_process(pid: int) -> None:
            registration.follow(config.tools, pid)

        session, expected = self._new_session(
            config, resume, first, own_agy_process=own_agy_process, fork_from=fork_from
        )
        try:
            await _start_external_session(session, resume=resume, fork_from=fork_from)
            identity = opened_identity(session, expected, fork_from=fork_from)
            if config.harness is not Harness.ANTIGRAVITY:
                registration.follow(config.tools, session.cli_pid)
            binary = await asyncio.to_thread(running_binary, session.cli_pid) if breaks else None
            await asyncio.to_thread(self._bind_session, agent, config, identity, binding, resume)
        except BaseException as error:
            try:
                await session.close(reason="session startup failed")
            finally:
                registration.close()
            if isinstance(error, Exception) and not isinstance(error, HarnessConfigurationError):
                raise HarnessStartError(session.harness, session.exit_code) from error
            raise
        self._context_usage.clear(agent)
        self._contexts[session] = _OpenSession(
            session,
            config,
            identity,
            SessionContext(
                ContextWindow(
                    resumed=resume is not None or fork_from is not None,
                    refresh_at=_REFRESH_AT[config.harness],
                )
            ),
            registration,
            tuple(file for file in (launcher, binary) if file is not None),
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
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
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
        with self._writes.local_turn_transaction(agent, write=False) as (_conn, _):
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
        fork_from: str | None = None,
    ) -> tuple[ExternalSession, str | None]:
        match config.harness:
            case Harness.CLAUDE_CODE:
                expected = resume
                if resume is None:
                    if first is None:
                        raise ValueError("A fresh Claude session requires an opening input")
                    expected = key_uuid(f"host-session:{first.key}")
                    if fork_from is not None and expected == fork_from:
                        raise ValueError("Forked Claude session id collides with source session")
                    path = project_record_path(config.provider_home, config.workspace, expected)
                    if path.exists() or path.is_symlink():
                        raise ValueError("The fresh Claude session already has a record")
                return open_host_claude_session(
                    config,
                    self._clock,
                    fresh=expected if resume is None else None,
                    fork_session=fork_from is not None,
                ), expected
            case Harness.CODEX:
                return self._open_codex(config, self._clock), resume
            case Harness.ANTIGRAVITY:
                return open_host_agy_session(
                    config, self._clock, on_process=own_agy_process
                ), resume
            case _:
                raise ValueError(f"Unsupported external harness: {config.harness}")

    def session_identity(self, session: HarnessSession) -> str:
        return self._contexts[session].identity

    async def close_session(self, session: HarnessSession, *, reason: str = "closed") -> None:
        context = self._contexts[session]
        try:
            await session.close(reason=reason)
        finally:
            context.registration.close()

    def forget_session(self, session: HarnessSession) -> None:
        """Release preparation state after the event reader has drained and projected EOF."""
        del self._contexts[session]

    def cli_pid(self, session: HarnessSession) -> int | None:
        return self._contexts[session].session.cli_pid

    async def broken_by_update(self, session: HarnessSession) -> bool:
        """Whether an update replaced the CLI under a process that cannot work without it."""
        files = self._contexts[session].cli_files
        return bool(files) and await asyncio.to_thread(lambda: any(f.replaced for f in files))

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, turn: HarnessTurn
    ) -> HarnessInput:
        if agent != turn.agent:
            raise ValueError("The input targets a different Agent")
        context = self._contexts[session]
        config = context.config

        async def read_compaction() -> int | None:
            return await asyncio.to_thread(context.compaction_boundary)

        messages = await self._input.members(turn, config)
        lead = await self.input_context.lead(context.given, turn, config, read_compaction)
        if isinstance(context.session, AgySession):
            guidance = agy_sdk_note(
                config.tools,
                display_to_user=config.display_to_user,
                browser="chrome" if config.shared_browser else None,
            )
            lead = "\n\n".join(filter(None, (lead, guidance)))
        return led_input(turn.key, lead, messages)

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        self.input_context.withdraw(self._contexts[session].given, key)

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
        if not (isinstance(event, ContextCompacted) and isinstance(session, AgySession)):
            await self.input_context.observe(agent, context.given, event, session.steer)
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


async def _start_external_session(
    session: ExternalSession, *, resume: str | None, fork_from: str | None
) -> None:
    if isinstance(session, ClaudeSession):
        await session.start(resume=fork_from if fork_from is not None else resume)
    elif fork_from is not None:
        await session.start(fork_from=fork_from)
    else:
        await session.start(resume=resume)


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


def stage_claude_fork_transcript(
    provider_home: Path, source_workspace: Path, child_workspace: Path, fork_from: str
) -> None:
    """Copy a Claude Code transcript into the child project directory without touching source.

    Idempotent when a staged non-symlink file already exists so a turn-boundary snapshot taken at
    fork time is not overwritten by later turns on the source agent.
    """
    src = project_record_path(provider_home, source_workspace, fork_from)
    dst = project_record_path(provider_home, child_workspace, fork_from)
    if src == dst:
        raise HarnessConfigurationError("Claude Code fork workspace matches source workspace")
    if dst.is_file() and not dst.is_symlink():
        return
    if not src.is_file():
        raise HarnessConfigurationError(f"Claude Code fork source transcript not found: {src}")
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dst.parent, prefix=".fork-", suffix=".jsonl")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        _ = shutil.copyfile(src, tmp)
        tmp.chmod(0o600)
        _ = tmp.replace(dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def remove_claude_fork_stage(
    provider_home: Path, source_workspace: Path, child_workspace: Path, fork_from: str
) -> None:
    src = project_record_path(provider_home, source_workspace, fork_from)
    staged = project_record_path(provider_home, child_workspace, fork_from)
    if staged != src:
        staged.unlink(missing_ok=True)


def _stage_claude_fork_transcript(config: HostHarnessConfig, fork_from: str) -> None:
    source_workspace = config.fork_source_workspace
    if source_workspace is None:
        raise HarnessConfigurationError("Claude Code fork is missing source_workspace")
    stage_claude_fork_transcript(
        config.provider_home, source_workspace, config.workspace, fork_from
    )


def _cleanup_claude_fork_stage(config: HostHarnessConfig) -> None:
    if config.harness is not Harness.CLAUDE_CODE:
        return
    fork_from, source_workspace = config.fork_from_session_id, config.fork_source_workspace
    if fork_from is None or source_workspace is None:
        return
    remove_claude_fork_stage(config.provider_home, source_workspace, config.workspace, fork_from)
