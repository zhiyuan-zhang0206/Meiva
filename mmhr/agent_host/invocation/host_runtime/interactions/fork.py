"""Host-local Agent Fork orchestration across all 4 harnesses."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Literal
from uuid import UUID

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.harness import ForkThreadRequest
from base.api_contracts.host.transport.web.submissions import MAX_LABEL_LENGTH
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.lm.harness.registry import FileSessionRegistry
from base.paths import agent_workspace_path, harness_root, harness_sessions_dir
from mmhr.agent_host.invocation.external.host_harness import (
    remove_claude_fork_stage,
    stage_claude_fork_transcript,
)
from mmhr.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    external_record_signature,
)
from mmhr.agent_host.invocation.external.meiva_harness_records import fork_thread
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.agent_host.invocation.settlement.open_turn import read_open_turn
from mmhr.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
)
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.inbox.quiet_notice import QUIET_NOTICE_PAYLOAD

from ..birth import ManagedBirthService, UnfinishedBirthError
from ..config import AgentConfig, ForkOrigin, NodeConfig
from ..provider_settings import resolve_target_machine
from ..registry.host_registry import HostRegistry

_log = logging.getLogger(__name__)


class ForkSourceNotFoundError(LookupError):
    """Source agent is not hosted on this node."""


class ForkSourceRunningError(RuntimeError):
    """Source agent is moving or otherwise cannot be snapshotted at this boundary."""


class ForkCrossMachineError(ValueError):
    """Requested target machine differs from the source agent's own host."""


class ForkHarnessMismatchError(ValueError):
    """Requested harness differs from the source agent's active harness."""


class ForkUnavailableError(ValueError):
    """Source agent has no forkable local session."""


@dataclass(frozen=True, slots=True)
class ForkRequest:
    source_agent: UUID
    label: str | None = None
    prompt: str | None = None
    machine: str | None = None
    harness: Harness | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    display_to_user: bool = True
    parent: UUID | None = None
    prompt_kind: InboxKind = InboxKind.USER
    prompt_principal: OriginPrincipal | None = None


@dataclass(frozen=True, slots=True)
class ForkResult:
    agent: UUID
    alias: int | None
    node: str
    harness: Harness
    model: str
    reasoning_effort: str | None
    label: str | None
    status: Literal["forked", "scheduled"]
    entry: AgentConfig | None = None


@dataclass(frozen=True, slots=True)
class _PendingFork:
    child_agent: UUID
    request: ForkRequest
    source_harness: Harness
    model: str
    effort: str | None
    label: str
    source_alias: int | None
    source_label: str | None


def _default_fork_label(source_label: str | None, source_alias: int | None, source_id: UUID) -> str:
    name = source_label or (f"#{source_alias}" if source_alias is not None else str(source_id)[:8])
    prefix = "Fork of "
    return f"{prefix}{name}"[:MAX_LABEL_LENGTH]


def _fork_note(
    child: AgentConfig,
    child_alias: int | None,
    source: AgentConfig,
    source_alias: int | None,
    source_label: str | None,
    *,
    workspace: Path,
) -> str:
    child_tag = f"#{child_alias} ({child.agent})" if child_alias is not None else str(child.agent)
    src_bits = [str(source.agent)]
    if source_alias is not None:
        src_bits.insert(0, f"#{source_alias}")
    if source_label:
        src_bits.append(f"({source_label})")
    src_tag = " ".join(src_bits)
    return (
        f"You were forked from agent {src_tag} on harness {child.harness.value}.\n"
        f"- Your new agent identity: {child_tag}\n"
        f"- Your new workspace: {workspace}\n"
        "You inherited the conversation context up to the fork point, and your session is now "
        "independent of the source agent."
    )


def _unlink_meiva_db(meiva_home: Path, agent: UUID) -> None:
    agent_dir = harness_root(meiva_home) / "state" / "agents" / str(agent)
    for name in ("meiva_harness.db", "meiva_harness.db-wal", "meiva_harness.db-shm"):
        (agent_dir / name).unlink(missing_ok=True)
    with suppress(OSError):
        agent_dir.rmdir()


class HostForkService:
    """Fork an agent on the same host and harness immediately when idle, or at turn end."""

    def __init__(
        self,
        *,
        node: str,
        config: NodeConfig,
        meiva_home: Path,
        user_home: Path,
        darwin: bool,
        environ: dict[str, str],
        registry: HostRegistry,
        writes: HostLocalWrites,
        births: ManagedBirthService | None,
        is_running: Callable[[UUID], bool],
        active_harness: Callable[[UUID], Harness | None],
        active_model: Callable[[AgentConfig], str | None],
        active_effort: Callable[[AgentConfig], str | None],
        alias_for: Callable[[UUID], int | None],
        label_for: Callable[[UUID], str | None],
        other_hosts: frozenset[str] = frozenset(),
        local_principal: OriginPrincipal | None = None,
        agent_lock: Callable[[UUID], asyncio.Lock] | None = None,
        wake_agent: Callable[[UUID], None] | None = None,
        notify_timeline: Callable[[UUID], None] | None = None,
    ) -> None:
        self._node = node
        self._config = config
        self._meiva_home = meiva_home
        self._user_home = user_home
        self._darwin = darwin
        self._environ = dict(environ)
        self._registry = registry
        self._writes = writes
        self._births = births
        self._is_running = is_running
        self._active_harness = active_harness
        self._active_model = active_model
        self._active_effort = active_effort
        self._alias_for = alias_for
        self._label_for = label_for
        self._other_hosts = other_hosts
        self._local_principal = local_principal or OriginPrincipal(f"user:{config.cluster}")
        self._agent_lock = agent_lock
        self._local_locks: dict[UUID, asyncio.Lock] = {}
        self._wake_agent = wake_agent
        self._notify_timeline = notify_timeline
        self._pending: dict[UUID, deque[_PendingFork]] = {}

    def _lock_for(self, agent: UUID) -> asyncio.Lock:
        if self._agent_lock is not None:
            return self._agent_lock(agent)
        return self._local_locks.setdefault(agent, asyncio.Lock())

    def has_pending(self, source_agent: UUID) -> bool:
        queue = self._pending.get(source_agent)
        return bool(queue)

    def _resolve_source(self, source_agent: UUID) -> AgentConfig:
        entry = self._registry.agents.get(source_agent)
        if entry is None or not entry.activate:
            raise ForkSourceNotFoundError(
                f"Agent {source_agent} is not active on host {self._node}"
            )
        if entry.moving is not None:
            raise ForkSourceRunningError(
                f"Agent {source_agent} is currently moving to {entry.moving.target}"
            )
        if entry.runner is not Runner.HOST:
            raise ForkUnavailableError(
                f"Agent {source_agent} uses runner {entry.runner.value!r} and has no local session to fork"
            )
        return entry

    def _has_open_turn(self, source_agent: UUID) -> bool:
        with self._writes.local_turn_transaction(source_agent, write=False) as (conn, _):
            return read_open_turn(conn) is not None

    def _require_source_idle(self, source_agent: UUID) -> None:
        if self._is_running(source_agent):
            raise ForkSourceRunningError(
                f"Agent {source_agent} is currently running a turn; wait until it is idling before forking"
            )
        if self._has_open_turn(source_agent):
            raise ForkSourceRunningError(
                f"Agent {source_agent} has an open turn; wait until it is idling before forking"
            )

    def _resolve_external_session(self, entry: AgentConfig, harness: Harness) -> str:
        provider_home = NodeConfig.default_external_provider_home(harness.value, self._user_home)
        source_kind = harness.value
        if source_kind not in ("claude_code", "codex", "antigravity"):
            raise ForkUnavailableError(f"Harness {harness.value!r} does not support external fork")
        record_source = ExternalRecordSource(
            source_kind, provider_home, agent_workspace_path(self._meiva_home, entry.agent)
        )
        registry = FileSessionRegistry(harness_sessions_dir(home=self._writes.node.host_db.parent))
        binding = registry.load(entry.agent.int, harness=harness.value)
        if binding is not None and external_record_signature(record_source, binding.session_id):
            return binding.session_id
        with self._writes.local_turn_transaction(entry.agent, write=False) as (conn, _):
            latest = latest_projected_turn(conn, harness=harness.value)
        if latest is not None and external_record_signature(
            record_source, latest.result.session_id
        ):
            return latest.result.session_id
        raise ForkUnavailableError(
            f"Agent {entry.agent} has no local {harness.value} session record to fork yet"
        )

    def _clone_meiva_state(self, source: AgentConfig, child: AgentConfig) -> None:
        executable = self._config.meiva_harness_executable
        if executable is None:
            raise ForkUnavailableError("Meiva Harness executable is not configured on this host")
        request = ForkThreadRequest(
            version=3,
            type="fork_thread",
            source_agent=source.agent,
            source_thread_id=source.meiva_thread_id,
            target_agent=child.agent,
            target_thread_id=child.meiva_thread_id,
            meiva_home=self._meiva_home,
            darwin=self._darwin,
        )
        try:
            _ = fork_thread(executable, self._environ, request)
        except Exception as exc:
            raise ForkUnavailableError(f"Could not fork Meiva Harness state: {exc}") from exc

    def _resolve_fork_harness(self, source: AgentConfig, request: ForkRequest) -> Harness:
        if request.machine is not None:
            target_node = resolve_target_machine(
                request.machine, local_node=self._node, other_hosts=self._other_hosts
            )
            if target_node != self._node:
                raise ForkCrossMachineError(
                    f"Fork must run on the source agent's host {self._node!r}, not {target_node!r}"
                )
        source_harness = self._active_harness(source.agent) or source.harness
        if request.harness is not None and request.harness is not source_harness:
            raise ForkHarnessMismatchError(
                f"Fork harness {request.harness.value!r} must match source harness "
                f"{source_harness.value!r}"
            )
        if source_harness is Harness.MEIVA and self._config.meiva_harness_executable is None:
            raise ForkUnavailableError("Meiva Harness executable is not configured on this host")
        return source_harness

    def _resolve_fork_settings(
        self, source: AgentConfig, request: ForkRequest
    ) -> tuple[str, str | None, str, int | None, str | None]:
        model = request.model or self._active_model(source) or source.model
        if model is None or not model.strip():
            raise ForkUnavailableError(f"Source agent {source.agent} has no configured model")
        effort = (
            request.reasoning_effort
            if request.reasoning_effort is not None
            else self._active_effort(source)
        )
        source_alias = self._alias_for(source.agent)
        source_label = self._label_for(source.agent)
        cleaned_label = request.label.strip() if request.label is not None else ""
        label = cleaned_label or _default_fork_label(source_label, source_alias, source.agent)
        return model, effort, label, source_alias, source_label

    def _build_pending(
        self, child_agent: UUID, request: ForkRequest
    ) -> tuple[AgentConfig, _PendingFork]:
        _ = self._require_births()
        if request.prompt is not None:
            InboundRequest.require_content(request.prompt)
        source = self._resolve_source(request.source_agent)
        source_harness = self._resolve_fork_harness(source, request)
        model, effort, label, source_alias, source_label = self._resolve_fork_settings(
            source, request
        )
        return source, _PendingFork(
            child_agent=child_agent,
            request=request,
            source_harness=source_harness,
            model=model,
            effort=effort,
            label=label,
            source_alias=source_alias,
            source_label=source_label,
        )

    def _enqueue(self, item: _PendingFork) -> ForkResult:
        self._pending.setdefault(item.request.source_agent, deque()).append(item)
        if self._wake_agent is not None:
            self._wake_agent(item.request.source_agent)
        _log.info(
            "Scheduled fork %s from %s (%s) for next idle turn boundary",
            item.child_agent,
            item.request.source_agent,
            item.source_harness.value,
        )
        return ForkResult(
            agent=item.child_agent,
            alias=None,
            node=self._node,
            harness=item.source_harness,
            model=item.model,
            reasoning_effort=item.effort,
            label=item.label,
            status="scheduled",
        )

    def _require_births(self) -> ManagedBirthService:
        if self._births is None:
            raise ForkUnavailableError("Agent creation is not enabled on this host")
        return self._births

    async def _execute_fork(self, item: _PendingFork, source: AgentConfig) -> ForkResult:
        births = self._require_births()
        source_harness = item.source_harness
        source_session_id = (
            None
            if source_harness is Harness.MEIVA
            else await asyncio.to_thread(self._resolve_external_session, source, source_harness)
        )
        origin = ForkOrigin(
            source_agent=source.agent,
            source_harness=source_harness,
            source_session_id=source_session_id,
        )
        claude_home = (
            NodeConfig.default_external_provider_home(source_harness.value, self._user_home)
            if source_harness is Harness.CLAUDE_CODE
            else None
        )
        prompt_principal = item.request.prompt_principal or self._local_principal
        source_workspace = agent_workspace_path(self._meiva_home, source.agent)

        def prepare_state(child: AgentConfig) -> None:
            self._require_source_idle(source.agent)
            if source_harness is Harness.MEIVA:
                self._clone_meiva_state(source, child)
            elif claude_home is not None and source_session_id is not None:
                stage_claude_fork_transcript(
                    claude_home,
                    source_workspace,
                    agent_workspace_path(self._meiva_home, child.agent),
                    source_session_id,
                )

        def cleanup_state(child: AgentConfig) -> None:
            if source_harness is Harness.MEIVA:
                _unlink_meiva_db(self._meiva_home, child.agent)
            elif claude_home is not None and source_session_id is not None:
                remove_claude_fork_stage(
                    claude_home,
                    agent_workspace_path(self._meiva_home, child.agent),
                    source_session_id,
                )

        def after_register(child: AgentConfig, alias: int | None) -> None:
            note = _fork_note(
                child,
                alias,
                source,
                item.source_alias,
                item.source_label,
                workspace=agent_workspace_path(self._meiva_home, child.agent),
            )
            _ = self._writes.store_notice(
                InboundRequest(
                    agent=child.agent,
                    principal=OriginPrincipal("system"),
                    operation_key=OperationKey(f"fork-origin:{child.agent}"),
                    kind=InboxKind.SYSTEM_NOTICE,
                    content=note,
                    payload_json=QUIET_NOTICE_PAYLOAD,
                )
            )
            if item.request.prompt is not None:
                _ = self._writes.accept(
                    InboundRequest(
                        agent=child.agent,
                        principal=prompt_principal,
                        operation_key=OperationKey(f"birth-prompt:{child.agent}"),
                        kind=item.request.prompt_kind,
                        content=item.request.prompt,
                    )
                )

        entry, alias = await births.create_fork_agent(
            agent=item.child_agent,
            harness=source_harness,
            model=item.model,
            reasoning_effort=item.effort,
            parent=item.request.parent,
            label=item.label,
            display_to_user=item.request.display_to_user,
            fork_origin=origin,
            prepare_state=prepare_state,
            cleanup_state=cleanup_state,
            after_register=after_register,
        )
        _log.info("Forked agent %s from %s (%s)", entry.agent, source.agent, source_harness.value)
        return ForkResult(
            agent=entry.agent,
            alias=alias,
            node=self._node,
            harness=entry.harness,
            model=entry.model or "",
            reasoning_effort=entry.reasoning_effort,
            label=entry.label,
            status="forked",
            entry=entry,
        )

    def _note_scheduled_failure(self, item: _PendingFork, reason: str) -> None:
        source_agent = item.request.source_agent
        _log.warning(
            "Scheduled fork %s from %s failed at turn boundary: %s",
            item.child_agent,
            source_agent,
            reason,
        )
        try:
            _ = self._writes.store_notice(
                InboundRequest(
                    agent=source_agent,
                    principal=OriginPrincipal("system"),
                    operation_key=OperationKey(f"fork-failed:{item.child_agent}"),
                    kind=InboxKind.SYSTEM_NOTICE,
                    content=f"Scheduled fork {item.label!r} could not be created: {reason}",
                    payload_json=QUIET_NOTICE_PAYLOAD,
                )
            )
        except (NotCurrentHostError, OSError, SQLiteError) as error:
            _log.warning(
                "Could not record failed scheduled fork notice on %s: %s", source_agent, error
            )
            return
        if self._notify_timeline is not None:
            self._notify_timeline(source_agent)

    async def fork(self, request: ForkRequest) -> ForkResult:
        births = self._require_births()
        child_agent = births.allocate_agent()
        source, item = self._build_pending(child_agent, request)
        lock = self._lock_for(source.agent)
        # Never block HTTP/SDK/MCP behind an in-flight open/compact/send holding the lane lock.
        if lock.locked() or self._is_running(source.agent) or self.has_pending(source.agent):
            return self._enqueue(item)
        async with lock:
            source, item = self._build_pending(child_agent, request)
            if (
                self._is_running(source.agent)
                or self.has_pending(source.agent)
                or await asyncio.to_thread(self._has_open_turn, source.agent)
            ):
                return self._enqueue(item)
            return await self._execute_fork(item, source)

    def _resolve_scheduled_source(self, source_agent: UUID, expected: Harness) -> AgentConfig:
        source = self._resolve_source(source_agent)
        current_harness = self._active_harness(source.agent) or source.harness
        if current_harness is not expected:
            raise ForkHarnessMismatchError(
                f"Source harness changed from {expected.value!r} to "
                f"{current_harness.value!r} before fork could run"
            )
        return source

    async def drain_pending(self, source_agent: UUID) -> bool:
        """Drain scheduled forks at the idle turn boundary; caller holds `agent_lock` and `uncut`.

        Returns False only when the source is transiently busy or has an open turn so the lane
        retries before starting the next turn. Final failures pop the item and post a quiet
        notice so a broken fork never blocks the source agent.
        """
        queue = self._pending.get(source_agent)
        if not queue:
            return True
        if self._is_running(source_agent) or await asyncio.to_thread(
            self._has_open_turn, source_agent
        ):
            return False
        while queue:
            item = queue[0]
            try:
                source = self._resolve_scheduled_source(source_agent, item.source_harness)
                _ = await self._execute_fork(item, source)
            except ForkSourceRunningError as exc:
                entry = self._registry.agents.get(source_agent)
                if entry is not None and entry.moving is not None:
                    _ = queue.popleft()
                    await asyncio.to_thread(self._note_scheduled_failure, item, str(exc))
                    continue
                return False
            except (
                ForkSourceNotFoundError,
                ForkCrossMachineError,
                ForkHarnessMismatchError,
                ForkUnavailableError,
                OSError,
                RuntimeError,
                SQLiteError,
                ValueError,
            ) as exc:
                _ = queue.popleft()
                await asyncio.to_thread(self._note_scheduled_failure, item, str(exc))
                continue
            _ = queue.popleft()
        _ = self._pending.pop(source_agent, None)
        return True


def fork_error_status(exc: Exception) -> int | None:
    if isinstance(exc, ForkSourceNotFoundError):
        return 404
    if isinstance(exc, ForkSourceRunningError):
        return 409
    if isinstance(exc, (ForkCrossMachineError, ForkHarnessMismatchError, ForkUnavailableError)):
        return 400
    if isinstance(exc, UnfinishedBirthError):
        return 503
    return None
