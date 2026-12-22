import argparse
import asyncio
import hashlib
import logging
import secrets
import stat
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Set
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.identity import build_agent_uuid, parse_agent_uuid
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.host.atomic_io import fsync_parent
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.agent_numbers import (
    AgentNumberStore,
    HistoricalAgentNumbers,
    has_durable_number_head,
)
from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock
from meiva_meta_harness.domain.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.domain.peer_contract.trust import PeerContractError
from meiva_meta_harness.storage.schemas.host import HOST_DB

from .config import (
    AgentConfig,
    ChatBirthConfig,
    HostConfig,
    ManagedBirthFacts,
    MeivaHarnessProfile,
    RouteConfig,
    StrictJSON,
    read_bootstrap_config,
    read_config,
    read_host_json,
    require_directory,
    require_executable,
    require_external_directory,
)
from .provider_settings import (
    build_local_birth_profiles,
    resolve_target_machine,
    select_birth_profile,
    select_user_birth_profile,
)
from .registry.host_registry import HostRegistry
from .registry_store import read_stored_registry

_log = logging.getLogger(__name__)


class BirthReceipt(StrictJSON):
    workspace: Path
    route: RouteConfig


@dataclass(frozen=True, slots=True)
class BirthRequest:
    home: Path
    config: Path
    workspace_root: Path
    model: str | None


@dataclass(frozen=True, slots=True)
class PreparedBirth:
    agent: UUID
    alias: int | None
    workspace: Path
    entry: AgentConfig
    kind: Literal["configured", "managed"]


def configure_birth(
    request: BirthRequest,
    *,
    allocate_agent: Callable[[], UUID],
    registry: HostRegistry,
) -> BirthReceipt:
    home = require_directory(request.home)
    lock = HeldInstanceLock(home)
    try:
        locked = lock.claim_host_home()
        if registry.home != locked:
            raise ValueError("birth registry must belong to the locked home")
        if read_stored_registry(registry.database) is None:
            raw = read_host_json(request.config, home=locked)
            _ = read_bootstrap_config(request.config, home=locked)
            registry.seed(source_sha256=hashlib.sha256(raw).hexdigest())
        config = read_config(request.config, home=locked)
        workspace_root = require_external_directory(request.workspace_root, home=locked)
        agent = parse_agent_uuid(allocate_agent())
        prepared = _prepare_configured_birth(
            agent=agent,
            workspace_root=workspace_root,
            model=request.model,
            node=config.node,
        )
        try:
            registry.register(prepared.entry, prepared.kind)
        except BaseException:
            _discard_birth_workspace(prepared.workspace)
            raise
    finally:
        lock.close()
    return BirthReceipt(
        workspace=prepared.workspace,
        route=RouteConfig(agent=prepared.agent, host_node=config.node),
    )


def _prepare_configured_birth(
    *,
    agent: UUID,
    workspace_root: Path,
    model: str | None,
    node: str,
) -> PreparedBirth:
    workspace = _create_workspace(workspace_root, agent, managed=False)
    try:
        entry = AgentConfig(
            agent=agent,
            workspace=workspace,
            activate=True,
            model=model,
            host_node=node,
        )
    except BaseException:
        _discard_birth_workspace(workspace)
        raise
    return PreparedBirth(agent, None, workspace, entry, "configured")


def _managed_entry(
    *,
    agent: UUID,
    workspace: Path,
    profile: ChatBirthConfig,
    model: str | None,
    reasoning_effort: str | None,
    node: str,
    facts: ManagedBirthFacts,
) -> AgentConfig:
    return AgentConfig(
        agent=agent,
        workspace=workspace,
        activate=True,
        harness=profile.harness,
        meiva_harness=_meiva_harness_profile(profile.harness, facts.alias),
        model=model,
        reasoning_effort=(
            profile.reasoning_effort if reasoning_effort is None else reasoning_effort
        ),
        host_node=node,
        managed_birth=facts,
    )


def _meiva_harness_profile(harness: Harness, alias: int | None) -> MeivaHarnessProfile | None:
    """A born Meiva Harness Agent keeps its thread under its own Agent number; its label
    stays in the managed birth facts."""
    if harness is not Harness.MEIVA:
        return None
    if alias is None:
        raise PeerContractError("A Meiva Harness birth requires an Agent number")
    return MeivaHarnessProfile(thread_id=alias, delivery="prefix")


def _create_workspace(root: Path, agent: UUID, *, managed: bool) -> Path:
    if managed:
        path = root / str(agent)
        try:
            path.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise PeerContractError("Child birth workspace already exists") from exc
    else:
        path = Path(tempfile.mkdtemp(prefix=f"{agent}-", dir=root))
    try:
        _ = _canonical_workspace(path, root=root)
        if managed:
            _require_private_empty_workspace(path, root)
        fsync_parent(path)
    except BaseException:
        _discard_birth_workspace(path)
        raise
    return path


def _require_private_empty_workspace(path: Path, root: Path) -> None:
    info = path.stat(follow_symlinks=False)
    if (
        info.st_uid != root.stat().st_uid
        or stat.S_IMODE(info.st_mode) != 0o700
        or any(path.iterdir())
    ):
        raise PeerContractError("Child birth workspace must be private and empty")


def _canonical_workspace(path: Path, *, root: Path) -> Path:
    if path.parent != root or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("birth workspace must be a canonical child of the workspace root")
    return path


def _discard_birth_workspace(path: Path) -> None:
    try:
        path.rmdir()
    except OSError as exc:
        _log.warning("Could not remove failed birth workspace %s: %s", path, exc)


def fresh_agent(clock: Clock) -> UUID:
    return build_agent_uuid(
        timestamp_ms=int(clock.now().timestamp() * 1_000), random_bytes=secrets.token_bytes(10)
    )


def _managed_child_can_start(
    config: HostConfig,
    profiles: Mapping[Harness, ChatBirthConfig],
    entry: AgentConfig,
) -> bool:
    facts = entry.managed_birth
    if facts is None:
        raise PeerContractError("Managed birth facts are absent")
    profile = profiles.get(entry.harness)
    if profile is None:
        raise PeerContractError("Managed child harness is not configured on this node")
    if not entry.activate or entry.host_node != config.node:
        raise PeerContractError("Managed birth differs from its configured profile")
    try:
        _ = _canonical_workspace(entry.workspace, root=profile.workspace_root)
    except (OSError, RuntimeError, ValueError) as exc:
        _log.error(
            "Agent %s stays inactive because its workspace could not open: %s", entry.agent, exc
        )
        return False
    return True


@dataclass(frozen=True, slots=True)
class ManagedBirthState:
    config: HostConfig
    profiles: tuple[ChatBirthConfig, ...]
    registry: HostRegistry

    @property
    def home(self) -> Path:
        return self.registry.home


def prepare_managed_birth(
    config: HostConfig,
    *,
    registry: HostRegistry,
    meiva_home: Path,
) -> ManagedBirthState | None:
    home = registry.home
    if any(entry.managed_birth is not None for entry in config.agents):
        raise ValueError("Managed births must belong to the private runtime state")
    if not config.enable_sdk:
        return None
    profiles = build_local_birth_profiles(config, home=home, meiva_home=meiva_home)
    if not profiles:
        return None
    by_harness = {profile.harness: profile for profile in profiles}
    children = [
        entry
        for entry in registry.managed_children()
        if _managed_child_can_start(config, by_harness, entry)
    ]
    combined = HostConfig.model_validate(
        {**config.model_dump(exclude_unset=True), "agents": [*config.agents, *children]}
    )
    return ManagedBirthState(combined, profiles, registry)


# meiva:note
# A caller scope holds the host's commit gate, a plain `threading.Lock`, from its entry to its
# exit. Enter it, do the work and leave it inside one worker-thread call. Held across an `await`
# on the event loop, it deadlocks the host: the next coroutine that takes the gate blocks the
# loop, and only the loop can resume the holder.
type BirthCallerScope = Callable[[], AbstractContextManager[None]]
type BindSession = Callable[[Connection, UUID], None]


class ManagedBirthService:
    def __init__(
        self,
        state: ManagedBirthState,
        writes: HostLocalWrites,
        aliases: LegacyAgentAliases | None,
        now: Callable[[], datetime],
        allocate: Callable[[], UUID],
        register: Callable[[AgentConfig], Awaitable[None]],
        stopping: asyncio.Event,
        *,
        active: Set[UUID] | None = None,
        peer_nodes: frozenset[str] = frozenset(),
        historical_numbers: HistoricalAgentNumbers | None = None,
    ) -> None:
        self._state, self._writes, self._now = state, writes, now
        self._allocate, self._register, self._stopping = allocate, register, stopping
        self._serial = asyncio.Lock()
        self._entries = {entry.agent: entry for entry in state.config.agents}
        self._active = active
        self._peer_nodes = peer_nodes
        self._historical_numbers = historical_numbers
        numbering = state.config.agent_numbering
        self._numbers = (
            None if numbering is None else AgentNumberStore(state.config.node, numbering)
        )
        if self._numbers is None:
            has_managed = any(entry.managed_birth is not None for entry in state.config.agents)
            node = self._writes.node
            with HOST_DB.read(node.host_db, timeout_s=node.timeout_s) as conn:
                has_head = has_durable_number_head(conn)
            if has_head:
                raise PeerContractError(
                    "Host has durable Agent numbering state in host.db but no "
                    "agent_numbering registry document"
                )
            if has_managed:
                raise PeerContractError(
                    "Host has managed children but no agent_numbering registry document"
                )
        else:
            self._numbers.validate_aliases(aliases)
            with self._number_write() as conn:
                self._numbers.initialize(conn)
                for entry in state.config.agents:
                    facts = entry.managed_birth
                    if facts is not None and facts.alias != self._numbers.number(conn, entry.agent):
                        raise PeerContractError("Managed birth has no matching Agent number")

    def _number_write(self) -> AbstractContextManager[Connection]:
        node = self._writes.node
        return HOST_DB.write(node.host_db, darwin=node.darwin, timeout_s=node.timeout_s)

    def lookup(self, alias: int) -> UUID | None:
        if self._numbers is None:
            return None
        node = self._writes.node
        with HOST_DB.read(node.host_db, timeout_s=node.timeout_s) as conn:
            current = self._numbers.agent(conn, alias)
            if current is None and self._historical_numbers is not None:
                return self._historical_numbers.agent(conn, alias)
            return current

    def number(self, agent: UUID) -> int | None:
        if self._numbers is None:
            return None
        node = self._writes.node
        with HOST_DB.read(node.host_db, timeout_s=node.timeout_s) as conn:
            current = self._numbers.number(conn, agent)
            if current is None and self._historical_numbers is not None:
                return self._historical_numbers.number(conn, agent)
            return current

    def resolve_host(self, target: str | None) -> str:
        return resolve_target_machine(
            target, local_node=self._state.config.node, peer_nodes=self._peer_nodes
        )

    def write_number_binding(self, write: Callable[[Connection, AgentNumberStore], None]) -> None:
        if self._numbers is None:
            raise PeerContractError("Managed birth has no Agent number slot")
        with self._number_write() as conn:
            write(conn, self._numbers)

    def _is_authorized_parent(self, parent: UUID) -> bool:
        entry = self._entries.get(parent)
        return (
            entry is not None
            and entry.activate
            and (self._active is None or parent in self._active)
        )

    def _require_authorized_parent(self, parent: UUID) -> None:
        if not self._is_authorized_parent(parent):
            raise PrincipalNotAuthorizedError("Caller has no active managed child birth grant")

    def _require_active_profiles(self) -> tuple[ChatBirthConfig, ...]:
        if self._stopping.is_set():
            raise RuntimeError("Host is stopping")
        if self._numbers is None:
            raise RuntimeError(
                "Local child birth is unavailable: host agent numbering is not configured"
            )
        if not self._state.profiles:
            raise RuntimeError(
                "Local child birth is unavailable: no local child birth harnesses are configured"
            )
        return self._state.profiles

    def _active_profiles(self) -> tuple[ChatBirthConfig, ...]:
        if self._numbers is None or self._stopping.is_set():
            return ()
        return self._state.profiles

    def _parent_profiles(self, parent: UUID) -> tuple[ChatBirthConfig, ...]:
        if not self._is_authorized_parent(parent):
            return ()
        return self._active_profiles()

    def allows_parent(self, parent: UUID) -> bool:
        return bool(self._parent_profiles(parent))

    def authorize_remote_spawn(self, parent: UUID, request: SpawnAgent) -> str:
        self._require_authorized_parent(parent)
        _ = self._require_active_profiles()
        _require_spawn_text(request)
        return self.resolve_host(request.machine)

    def permits_spawn(self, parent: UUID, request: SpawnAgent) -> bool:
        try:
            _ = self._select_profile(parent, request)
        except (PrincipalNotAuthorizedError, RuntimeError, ValueError):
            return False
        return True

    def _select_profile(
        self, parent: UUID | None, request: SpawnAgent, *, remote: bool = False
    ) -> ChatBirthConfig:
        if not remote and parent is not None:
            self._require_authorized_parent(parent)
        choices = self._require_active_profiles()
        if self.resolve_host(request.machine) != self._state.config.node:
            raise ValueError("Child birth differs from its approved local scope")
        _require_spawn_text(request)
        parent_entry = None if (remote or parent is None) else self._entries.get(parent)
        default_harness = None if parent_entry is None else parent_entry.harness
        return select_birth_profile(choices, request, default_harness=default_harness)

    def _next_alias(self, numbers: AgentNumberStore) -> int:
        node = self._writes.node
        with HOST_DB.read(node.host_db, timeout_s=node.timeout_s) as conn:
            return numbers.next_alias(conn)

    def _meiva_harness_threads(self) -> set[int]:
        return {
            profile.thread_id
            for entry in self._entries.values()
            for profile in (entry.meiva_harness, entry.meiva_harness_fallback)
            if profile is not None
        }

    def _prepare_entry(
        self,
        *,
        profile: ChatBirthConfig,
        parent: UUID | None,
        spawner: UUID | None,
        model: str | None,
        reasoning_effort: str | None,
        label: str | None,
        display_to_user: bool,
    ) -> PreparedBirth:
        _ = require_executable(profile.executable)
        numbers = self._numbers
        if numbers is None:
            raise PeerContractError("Managed birth has no Agent number slot")
        agent = parse_agent_uuid(self._allocate())
        workspace_root = require_external_directory(profile.workspace_root, home=self._state.home)
        alias = self._next_alias(numbers)
        if profile.harness is Harness.MEIVA and alias in self._meiva_harness_threads():
            raise PeerContractError("The next Agent number is already a Meiva Harness thread")
        workspace = _create_workspace(workspace_root, agent, managed=True)
        try:
            facts = ManagedBirthFacts(
                parent=parent,
                spawner=spawner,
                alias=alias,
                label=label,
                display_to_user=display_to_user,
            )
            entry = _managed_entry(
                agent=agent,
                workspace=workspace,
                profile=profile,
                model=model,
                reasoning_effort=reasoning_effort,
                node=self._state.config.node,
                facts=facts,
            )
        except BaseException:
            _discard_birth_workspace(workspace)
            raise
        return PreparedBirth(agent, alias, workspace, entry, "managed")

    def _prepare_child(
        self,
        parent: UUID | None,
        request: SpawnAgent,
        *,
        remote: bool = False,
        spawner: UUID | None = None,
    ) -> PreparedBirth:
        profile = self._select_profile(parent, request, remote=remote)
        return self._prepare_entry(
            profile=profile,
            parent=parent,
            spawner=spawner,
            model=request.model,
            reasoning_effort=request.reasoning_effort,
            label=request.label,
            display_to_user=request.display_to_user,
        )

    def _prepare_user_agent(
        self,
        *,
        harness: Harness,
        model: str,
        reasoning_effort: str | None,
        label: str | None,
    ) -> PreparedBirth:
        choices = self._require_active_profiles()
        profile = select_user_birth_profile(
            choices,
            harness=harness,
            model=model,
            reasoning_effort=reasoning_effort,
        )
        return self._prepare_entry(
            profile=profile,
            parent=None,
            spawner=None,
            model=model,
            reasoning_effort=reasoning_effort,
            label=label,
            display_to_user=True,
        )

    def _prepare_bridge_agent(self, harness: Harness, label: str) -> PreparedBirth:
        profile = next(
            (choice for choice in self._require_active_profiles() if choice.harness is harness),
            None,
        )
        if profile is None:
            raise ValueError(f"{harness.value} is not configured on this host")
        return self._prepare_entry(
            profile=profile,
            parent=None,
            spawner=None,
            model=None,
            reasoning_effort=None,
            label=label,
            display_to_user=True,
        )

    def _commit_prepared(
        self, prepared: PreparedBirth, bind: BindSession | None = None
    ) -> tuple[AgentConfig, int]:
        numbers = self._numbers
        facts = prepared.entry.managed_birth
        if numbers is None or facts is None or facts.alias is None:
            raise PeerContractError("Managed child has no Agent number")
        if bind is not None:
            # The marked database exists before the Agent does, so no crash can leave a bound
            # Agent that the next boot would launch as a managed one.
            self._writes.create_bridge_home(prepared.agent)
        with self._state.registry.write() as conn:
            alias = numbers.allocate(conn, prepared.agent)
            if alias != facts.alias or alias != prepared.alias:
                raise PeerContractError("Agent number allocation differs from the prepared birth")
            self._state.registry.register_in(conn, prepared.entry, prepared.kind)
            if bind is not None:
                bind(conn, prepared.agent)
        return prepared.entry, alias

    async def _run_serialized_birth[T](self, commit: Callable[[], Awaitable[T]]) -> T:
        async def outcome() -> T | Exception:
            try:
                return await commit()
            except Exception as exc:
                return exc

        async with self._serial:
            if self._stopping.is_set():
                raise RuntimeError("Host is stopping")
            async with asyncio.TaskGroup() as tasks:
                job = tasks.create_task(outcome())
                try:
                    result = await asyncio.shield(job)
                except asyncio.CancelledError:
                    _ = await job
                    raise
            if isinstance(result, Exception):
                raise result
            return result

    def _birth_in_scope(
        self,
        prepare: Callable[[], PreparedBirth],
        scope: BirthCallerScope,
        bind: BindSession | None,
    ) -> tuple[AgentConfig, int]:
        with scope():
            prepared = prepare()
            try:
                return self._commit_prepared(prepared, bind)
            except BaseException:
                _discard_birth_workspace(prepared.workspace)
                raise

    async def _commit_prepared_birth(
        self,
        prepare: Callable[[], PreparedBirth],
        scope: BirthCallerScope,
        bind: BindSession | None = None,
    ) -> tuple[AgentConfig, int]:
        entry, alias = await asyncio.to_thread(self._birth_in_scope, prepare, scope, bind)
        if entry.agent not in self._entries:
            await self._register(entry)
            self._entries[entry.agent] = entry
        return entry, alias

    async def _commit_child(
        self,
        parent: UUID | None,
        request: SpawnAgent,
        scope: BirthCallerScope,
        *,
        remote: bool,
        spawner: UUID | None = None,
    ) -> tuple[AgentConfig, int]:
        async def commit() -> tuple[AgentConfig, int]:
            entry, alias = await self._commit_prepared_birth(
                lambda: self._prepare_child(parent, request, remote=remote, spawner=spawner),
                scope,
            )
            if request.prompt is not None:
                origin = (
                    EXTERNAL_MCP_PRINCIPAL if parent is None else OriginPrincipal(f"agent:{parent}")
                )
                _ = await asyncio.to_thread(
                    self._writes.accept,
                    InboundRequest(
                        entry.agent,
                        origin,
                        OperationKey(f"birth-prompt:{entry.agent}"),
                        "chat",
                        request.prompt,
                    ),
                )
            return entry, alias

        return await self._run_serialized_birth(commit)

    async def create_user_agent(
        self,
        *,
        harness: Harness,
        model: str,
        reasoning_effort: str | None,
        label: str | None,
    ) -> tuple[AgentConfig, int]:
        cleaned_label = label.strip() if label is not None else ""
        resolved_label = cleaned_label or None

        async def commit() -> tuple[AgentConfig, int]:
            return await self._commit_prepared_birth(
                lambda: self._prepare_user_agent(
                    harness=harness,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    label=resolved_label,
                ),
                nullcontext,
            )

        return await self._run_serialized_birth(commit)

    async def claim_session(
        self,
        *,
        harness: Harness,
        label: str,
        claimed: Callable[[], UUID | None],
        bind: BindSession,
    ) -> tuple[UUID, bool]:
        """The Agent of a native session and whether this claim created it.

        Births are serialized, so concurrent claims of one session reach one Agent.
        """

        async def commit() -> tuple[UUID, bool]:
            if (held := await asyncio.to_thread(claimed)) is not None:
                return held, False
            entry, _ = await self._commit_prepared_birth(
                lambda: self._prepare_bridge_agent(harness, label), nullcontext, bind
            )
            return entry.agent, True

        return await self._run_serialized_birth(commit)

    async def create_child(self, parent: UUID, request: SpawnAgent, scope: BirthCallerScope) -> int:
        _, alias = await self._commit_child(parent, request, scope, remote=False)
        return alias

    async def create_external_child(
        self, request: SpawnAgent, *, spawner: UUID
    ) -> tuple[int, UUID]:
        entry, alias = await self._commit_child(
            None, request, nullcontext, remote=True, spawner=spawner
        )
        return alias, entry.agent

    async def create_remote_child(
        self,
        parent: UUID,
        request: SpawnAgent,
        scope: BirthCallerScope,
    ) -> tuple[UUID, int]:
        entry, alias = await self._commit_child(parent, request, scope, remote=True)
        return entry.agent, alias


def _require_spawn_text(request: SpawnAgent) -> None:
    if (
        not request.model.strip()
        or (request.prompt is not None and not request.prompt.strip())
        or not request.label.strip()
    ):
        raise ValueError("Child birth has invalid model, prompt, or label")


class _Arguments(argparse.Namespace):
    home: Path
    config: Path
    workspace_root: Path
    model: str | None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Configure a fresh host-local Agent while the node is stopped."
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--workspace-root", type=Path, required=True)
    _ = parser.add_argument("--model", default=None)
    args = _Arguments()
    _ = parser.parse_args(namespace=args)
    clock = Clock(
        ClockConfig(timezone="UTC", authoritative_timezone="UTC"),
        timers=SYSTEM_TIMERS,
    )
    home = require_directory(args.home)
    receipt = configure_birth(
        BirthRequest(
            home,
            args.config,
            args.workspace_root,
            args.model,
        ),
        allocate_agent=lambda: fresh_agent(clock),
        registry=HostRegistry(home, darwin=sys.platform == "darwin", now=clock.now),
    )
    _ = sys.stdout.write(receipt.model_dump_json() + "\n")


if __name__ == "__main__":
    main()
