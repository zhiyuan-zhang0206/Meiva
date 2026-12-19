# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md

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
from uuid import UUID

from base.agents.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from base.agents.incarnation.host_sdk import SpawnAgent
from base.agents.incarnation.identity import build_agent_uuid, parse_agent_uuid
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.cluster.authority.peer_contract.agent_numbers import AgentNumberStore
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.trust import (
    PeerContractError,
    body_digest,
    canonical_json,
)
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.atomic_io import fsync_parent
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

from .config import (
    AgentConfig,
    ChatBirthConfig,
    HostConfig,
    ManagedBirthFacts,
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
)
from .registry.host_registry import (
    BirthIntent,
    BirthReservation,
    BirthWorkspace,
    HostRegistry,
    managed_birth_scope,
)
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
    operation_key: OperationKey
    model: str | None
    managed: ManagedBirthFacts | None = None
    prompt: str | None = None
    profile: ChatBirthConfig | None = None
    reasoning_effort: str | None = None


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
        agent = _configure_birth(
            request,
            config,
            request.config.resolve(strict=True),
            allocate_agent,
            registry,
        )
    finally:
        lock.close()
    return BirthReceipt(
        workspace=agent.workspace,
        route=RouteConfig(agent=agent.agent, host_node=agent.host_node),
    )


def _configure_birth(
    request: BirthRequest,
    config: HostConfig,
    scope: Path,
    allocate_agent: Callable[[], UUID],
    registry: HostRegistry,
) -> AgentConfig:
    home = registry.home
    workspace_root = require_external_directory(request.workspace_root, home=home)
    creation = BirthIntent(
        cluster=config.cluster,
        node=config.node,
        config=scope,
        workspace_root=workspace_root,
        operation_key=request.operation_key.value,
        model=request.model,
        harness=None if request.profile is None else request.profile.harness,
        managed=request.managed,
        prompt=request.prompt,
        reasoning_effort=request.reasoning_effort,
    )
    receipt = body_digest(request.operation_key.value.encode())
    intent = _reserve_identity(registry, receipt, creation, allocate_agent)
    reservation = _reserve_workspace(registry, receipt, intent)
    agent = _new_agent(reservation, request.profile)
    existing = registry.entry(agent.agent)
    if existing is not None and existing[1] != agent:
        raise ValueError("birth identity is already configured with different settings")
    if existing is None:
        registry.register(agent, "configured" if request.managed is None else "managed")
    return agent


def _reserve_identity(
    registry: HostRegistry,
    receipt: str,
    expected: BirthIntent,
    allocate: Callable[[], UUID],
) -> BirthReservation:
    reservation = registry.reservation(receipt)
    if reservation is not None:
        if reservation.intent != expected:
            raise OperationKeyConflictError(
                "birth operation key already identifies a different creation"
            )
        _ = parse_agent_uuid(reservation.agent)
        return reservation
    initial = BirthReservation(intent=expected, agent=parse_agent_uuid(allocate()))
    registry.reserve(receipt, initial)
    return initial


def _reserve_workspace(
    registry: HostRegistry,
    receipt: str,
    reservation: BirthReservation,
) -> BirthReservation:
    prior = reservation.workspace
    root = reservation.intent.workspace_root
    if prior is not None:
        actual = _workspace_evidence(prior.path, root=root)
        if prior != actual:
            raise ValueError("the committed birth workspace was replaced")
        return reservation
    path = (
        _fresh_workspace(root, reservation.agent)
        if reservation.intent.managed is None
        else _unfilled_child_workspace(root, reservation.agent)
    )
    actual = _workspace_evidence(path, root=root)
    fsync_parent(path)
    completed = BirthReservation(
        intent=reservation.intent,
        agent=reservation.agent,
        workspace=actual,
    )
    registry.reserve(receipt, completed)
    return completed


def _unfilled_child_workspace(root: Path, agent: UUID) -> Path:
    path = root / str(agent)
    path.mkdir(mode=0o700, exist_ok=True)
    _ = _workspace_evidence(path, root=root)
    info = path.stat(follow_symlinks=False)
    if (
        info.st_uid != root.stat().st_uid
        or stat.S_IMODE(info.st_mode) != 0o700
        or any(path.iterdir())
    ):
        raise PeerContractError("Uncommitted child workspace must be private and empty")
    return path


def _workspace_evidence(path: Path, *, root: Path) -> BirthWorkspace:
    if path.parent != root or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("birth workspace must be a canonical child of the workspace root")
    found = path.stat(follow_symlinks=False)
    return BirthWorkspace(path=path, device=found.st_dev, inode=found.st_ino)


def _new_agent(
    reservation: BirthReservation, profile: ChatBirthConfig | None = None
) -> AgentConfig:
    space = reservation.workspace
    if space is None:
        raise ValueError("birth has no committed workspace reservation")
    intent = reservation.intent
    if intent.managed is not None:
        if profile is None or (
            intent.harness is not None and intent.harness is not profile.harness
        ):
            raise PeerContractError("Managed birth requires a matching local provider harness")
        return AgentConfig(
            agent=reservation.agent,
            workspace=space.path,
            activate=True,
            harness=profile.harness,
            model=intent.model,
            reasoning_effort=intent.reasoning_effort or profile.reasoning_effort,
            codex_workspace_tools=profile.codex_workspace_tools,
            host_node=intent.node,
            managed_birth=intent.managed,
        )
    return AgentConfig(
        agent=reservation.agent,
        workspace=space.path,
        activate=True,
        model=intent.model,
        host_node=intent.node,
    )


def fresh_agent(clock: Clock) -> UUID:
    return build_agent_uuid(
        timestamp_ms=int(clock.now().timestamp() * 1_000), random_bytes=secrets.token_bytes(10)
    )


def _fresh_workspace(root: Path, agent: UUID) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"{agent}-", dir=root))


def _managed_child_can_start(
    config: HostConfig,
    state: Path,
    profiles: Mapping[Harness, ChatBirthConfig],
    registry: HostRegistry,
    entry: AgentConfig,
) -> bool:
    facts = entry.managed_birth
    if facts is None:
        raise PeerContractError("Managed birth facts are absent")
    reservation = registry.reservation(facts.receipt)
    if reservation is None:
        raise PeerContractError("Managed birth lacks its durable reservation")
    intent = reservation.intent
    profile = profiles.get(entry.harness)
    if profile is None:
        raise PeerContractError("Managed child harness is not configured on this node")
    workspace = reservation.workspace
    if (
        workspace is None
        or body_digest(intent.operation_key.encode()) != facts.receipt
        or (intent.cluster, intent.node, intent.config) != (config.cluster, config.node, state)
        or _new_agent(reservation, profile) != entry
    ):
        raise PeerContractError("Managed birth differs from its durable reservation")
    try:
        if workspace != _workspace_evidence(entry.workspace, root=profile.workspace_root):
            raise PeerContractError("Managed birth differs from its durable reservation")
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
    path: Path
    registry: HostRegistry

    @property
    def home(self) -> Path:
        return self.registry.home


def prepare_managed_birth(
    config: HostConfig,
    *,
    registry: HostRegistry,
    user_home: Path,
) -> ManagedBirthState | None:
    home = registry.home
    if any(entry.managed_birth is not None for entry in config.agents):
        raise ValueError("Managed births must belong to the private runtime state")
    if not config.enable_sdk:
        return None
    profiles = build_local_birth_profiles(config, home=home, user_home=user_home)
    if not profiles:
        return None
    by_harness = {profile.harness: profile for profile in profiles}
    state = managed_birth_scope(home)
    if state.resolve() != state:
        raise PeerContractError("Managed birth state must be local to the Host")
    children = [
        entry
        for entry in registry.managed_children()
        if _managed_child_can_start(config, state, by_harness, registry, entry)
    ]
    combined = HostConfig.model_validate(
        {**config.model_dump(exclude_unset=True), "agents": [*config.agents, *children]}
    )
    return ManagedBirthState(combined, profiles, state, registry)


type BirthCallerScope = Callable[[], AbstractContextManager[None]]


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
    ) -> None:
        self._state, self._writes, self._now = state, writes, now
        self._allocate, self._register, self._stopping = allocate, register, stopping
        self._serial = asyncio.Lock()
        self._entries = {entry.agent: entry for entry in state.config.agents}
        self._active = active
        numbering = state.config.agent_numbering
        self._numbers = (
            None if numbering is None else AgentNumberStore(state.config.node, numbering)
        )
        if self._numbers is not None:
            self._numbers.validate_aliases(aliases)
            with self._number_write() as conn:
                self._numbers.initialize(conn)
                for entry in state.config.agents:
                    facts = entry.managed_birth
                    if facts is not None and facts.alias != self._numbers.number(conn, entry.agent):
                        raise PeerContractError("Managed birth has no matching number reservation")

    def _number_write(self) -> AbstractContextManager[Connection]:
        node = self._writes.node
        return write_transaction(node.host_db, darwin=node.darwin, timeout_s=node.timeout_s)

    def lookup(self, alias: int) -> UUID | None:
        if self._numbers is None:
            return None
        node = self._writes.node
        with read_transaction(node.host_db, timeout_s=node.timeout_s) as conn:
            return self._numbers.agent(conn, alias)

    def number(self, agent: UUID) -> int | None:
        if self._numbers is None:
            return None
        node = self._writes.node
        with read_transaction(node.host_db, timeout_s=node.timeout_s) as conn:
            return self._numbers.number(conn, agent)

    def resolve_host(self, target: str | None) -> str:
        peer = self._state.config.peer
        peers: frozenset[str] = frozenset(peer.endpoints) if peer is not None else frozenset()
        return resolve_target_machine(target, local_node=self._state.config.node, peer_nodes=peers)

    def record_remote_alias(self, agent: UUID, alias: int) -> None:
        if self._numbers is None:
            raise PeerContractError("Managed birth has no Agent number slot")
        with self._number_write() as conn:
            self._numbers.record_remote(conn, agent, alias)

    def _active_profiles(self) -> tuple[ChatBirthConfig, ...]:
        if self._numbers is None or self._stopping.is_set():
            return ()
        return self._state.profiles

    def _parent_profiles(self, parent: UUID) -> tuple[ChatBirthConfig, ...]:
        entry = self._entries.get(parent)
        if (
            entry is None
            or not entry.activate
            or (self._active is not None and parent not in self._active)
        ):
            return ()
        return self._active_profiles()

    def allows_parent(self, parent: UUID) -> bool:
        return bool(self._parent_profiles(parent))

    def authorize_remote_spawn(self, parent: UUID, request: SpawnAgent) -> str:
        if not self._parent_profiles(parent):
            raise PrincipalNotAuthorizedError("Caller has no active managed child birth grant")
        _require_spawn_text(request)
        return self.resolve_host(request.machine)

    def permits_spawn(self, parent: UUID, request: SpawnAgent) -> bool:
        try:
            _ = self._select_profile(parent, request)
        except (PrincipalNotAuthorizedError, ValueError):
            return False
        return True

    def _select_profile(
        self, parent: UUID | None, request: SpawnAgent, *, remote: bool = False
    ) -> ChatBirthConfig:
        if remote or parent is None:
            choices = self._active_profiles()
        else:
            choices = self._parent_profiles(parent)
        if not choices:
            raise PrincipalNotAuthorizedError("Caller has no active local child birth harness")
        if self.resolve_host(request.machine) != self._state.config.node:
            raise ValueError("Child birth differs from its approved local scope")
        _require_spawn_text(request)
        parent_entry = None if (remote or parent is None) else self._entries.get(parent)
        default_harness = None if parent_entry is None else parent_entry.harness
        return select_birth_profile(choices, request, default_harness=default_harness)

    def _configure_child(
        self,
        parent: UUID | None,
        request: SpawnAgent,
        scope: BirthCallerScope,
        *,
        remote: bool = False,
        spawner: UUID | None = None,
    ) -> AgentConfig:
        state, numbers = self._state, self._numbers
        with scope():
            profile = self._select_profile(parent, request, remote=remote)
            _ = require_executable(profile.executable)
            if numbers is None:
                raise PeerContractError("Managed birth has no Agent number slot")
            caller_key = OperationKey(
                str(self._allocate()) if request.operation_key is None else request.operation_key
            )
            parent_key = _birth_parent_key(parent, spawner)
            scoped_key = OperationKey(
                "sdk-birth-v1:"
                + body_digest(canonical_json({"parent": parent_key, "key": caller_key.value}))
            )
            receipt = body_digest(scoped_key.value.encode())
            effort = request.reasoning_effort
            if effort == profile.reasoning_effort:
                effort = None
            intent = body_digest(
                canonical_json(
                    {
                        "parent": parent_key,
                        "harness": profile.harness.value,
                        "model": request.model,
                        **({"reasoning_effort": effort} if effort is not None else {}),
                        "prompt": request.prompt,
                        "label": request.label,
                        "visible": request.display_to_user,
                    }
                )
            )
            with self._number_write() as conn:
                reserved = numbers.reserve(conn, receipt, intent, self._allocate)
            facts = ManagedBirthFacts(
                receipt=receipt,
                parent=parent,
                spawner=spawner,
                alias=reserved.alias,
                label=request.label,
                display_to_user=request.display_to_user,
            )
            request_for_birth = BirthRequest(
                state.home,
                state.path,
                profile.workspace_root,
                scoped_key,
                request.model,
                facts,
                request.prompt,
                profile,
                effort,
            )
            entry = _configure_birth(
                request_for_birth,
                state.config,
                state.path,
                lambda: reserved.agent,
                state.registry,
            )
            if entry.agent != reserved.agent:
                raise PeerContractError(
                    "Birth reservation and Agent number identify different UUIDs"
                )
            return entry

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
            entry = await asyncio.to_thread(
                self._configure_child, parent, request, scope, remote=remote, spawner=spawner
            )
            if entry.agent not in self._entries:
                await self._register(entry)
                self._entries[entry.agent] = entry
            facts = entry.managed_birth
            if facts is None or facts.alias is None:
                raise PeerContractError("Managed child has no Agent number")
            if request.prompt is not None:
                origin = (
                    EXTERNAL_MCP_PRINCIPAL if parent is None else OriginPrincipal(f"agent:{parent}")
                )
                _ = await asyncio.to_thread(
                    self._writes.accept,
                    InboundRequest(
                        entry.agent,
                        origin,
                        OperationKey(f"birth-prompt:{facts.receipt}"),
                        "chat",
                        request.prompt,
                    ),
                )
            return entry, facts.alias

        async def outcome() -> tuple[AgentConfig, int] | Exception:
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

    async def create_child(self, parent: UUID, request: SpawnAgent, scope: BirthCallerScope) -> int:
        _, alias = await self._commit_child(parent, request, scope, remote=False)
        return alias

    async def create_external_child(
        self, parent: UUID | None, request: SpawnAgent, *, spawner: UUID
    ) -> tuple[int, UUID]:
        entry, alias = await self._commit_child(
            parent, request, nullcontext, remote=True, spawner=spawner
        )
        return alias, entry.agent

    async def create_remote_child(
        self,
        parent: UUID,
        parent_alias: int | None,
        request: SpawnAgent,
        scope: BirthCallerScope,
    ) -> tuple[UUID, int]:
        if parent_alias is not None:
            await asyncio.to_thread(self.record_remote_alias, parent, parent_alias)
        entry, alias = await self._commit_child(parent, request, scope, remote=True)
        return entry.agent, alias


def _birth_parent_key(parent: UUID | None, spawner: UUID | None) -> str:
    if parent is not None:
        return str(parent)
    return "external" if spawner is None else f"external:{spawner}"


def _require_spawn_text(request: SpawnAgent) -> None:
    if (
        not request.model.strip()
        or (request.prompt is not None and not request.prompt.strip())
        or (request.label is not None and not request.label.strip())
    ):
        raise ValueError("Child birth has invalid model, prompt, or label")


class _Arguments(argparse.Namespace):
    home: Path
    config: Path
    workspace_root: Path
    operation_key: str
    model: str | None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Configure a fresh host-local Agent while the node is stopped."
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--workspace-root", type=Path, required=True)
    _ = parser.add_argument("--operation-key", required=True)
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
            OperationKey(args.operation_key),
            args.model,
        ),
        allocate_agent=lambda: fresh_agent(clock),
        registry=HostRegistry(home, darwin=sys.platform == "darwin", now=clock.now),
    )
    _ = sys.stdout.write(receipt.model_dump_json() + "\n")


if __name__ == "__main__":
    main()
