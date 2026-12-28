import argparse
import asyncio
import hashlib
import logging
import secrets
import stat
import sys
import tempfile
from collections.abc import Awaitable, Callable, Set
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.agent_contract import DEFAULT_HARNESS, Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.identity import build_agent_uuid, parse_agent_uuid
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.host.atomic_io import fsync_parent
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.peer_contract.trust import PeerContractError

from .config import (
    AgentConfig,
    ChatBirthConfig,
    ForkOrigin,
    MeivaHarnessProfile,
    NodeConfig,
    StrictJSON,
    read_bootstrap_config,
    read_config,
    read_host_json,
    require_directory,
    require_executable,
    require_external_directory,
)
from .provider_settings import (
    CheckModel,
    build_local_birth_profiles,
    open_workspace_root,
    resolve_target_machine,
    select_birth_profile,
)
from .registry.host_registry import HostRegistry
from .registry_store import read_stored_registry

_log = logging.getLogger(__name__)


class BirthReceipt(StrictJSON):
    workspace: Path
    agent: UUID


@dataclass(frozen=True, slots=True)
class BirthRequest:
    home: Path
    config: Path
    workspace_root: Path
    model: str | None


@dataclass(frozen=True, slots=True)
class PreparedBirth:
    agent: UUID
    workspace: Path
    entry: AgentConfig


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
        _ = read_config(request.config, home=locked)
        workspace_root = require_external_directory(request.workspace_root, home=locked)
        agent = parse_agent_uuid(allocate_agent())
        prepared = _prepare_configured_birth(
            agent=agent,
            workspace_root=workspace_root,
            model=request.model,
        )
        _ = _register_birth(registry, prepared)
    finally:
        lock.close()
    return BirthReceipt(workspace=prepared.workspace, agent=prepared.agent)


def _prepare_configured_birth(
    *,
    agent: UUID,
    workspace_root: Path,
    model: str | None,
) -> PreparedBirth:
    workspace = _create_workspace(workspace_root, agent, managed=False)
    try:
        entry = AgentConfig(agent=agent, workspace=workspace, activate=True, model=model)
    except BaseException:
        _discard_birth_workspace(workspace)
        raise
    return PreparedBirth(agent, workspace, entry)


class UnfinishedBirthError(RuntimeError):
    """The Agent exists, but a later step of its birth failed. The message names the Agent and the
    step, so that whoever asked for it does not create it again."""

    def __init__(self, agent: UUID, message: str) -> None:
        super().__init__(message)
        self.agent = agent


type BindSession = Callable[[Connection, UUID], None]


def _register_birth(
    registry: HostRegistry,
    prepared: PreparedBirth,
    bind: BindSession | None = None,
    discard_state: Callable[[AgentConfig], None] | None = None,
) -> AgentConfig:
    """Commit the new Agent, or discard its workspace and state if surely nothing was committed. A
    COMMIT that raises may have reached the file, and then the Agent exists and works with them."""
    committing = False
    try:
        with registry.write() as conn:
            registry.register_in(conn, prepared.entry)
            if bind is not None:
                bind(conn, prepared.agent)
            committing = True
    except BaseException:
        if committing:
            _log.exception(
                "The birth of Agent %s may be committed; its workspace %s stays",
                prepared.agent,
                prepared.workspace,
            )
        else:
            _discard_birth_workspace(prepared.workspace)
            if discard_state is not None:
                discard_state(prepared.entry)
        raise
    return prepared.entry


def _managed_entry(
    *,
    agent: UUID,
    workspace: Path,
    profile: ChatBirthConfig,
    model: str | None,
    reasoning_effort: str | None,
    parent: UUID | None,
    label: str | None,
    display_to_user: bool,
    runner: Runner,
    fork_origin: ForkOrigin | None = None,
) -> AgentConfig:
    return AgentConfig(
        agent=agent,
        workspace=workspace,
        activate=True,
        runner=runner,
        harness=profile.harness,
        parent=parent,
        label=label,
        display_to_user=display_to_user,
        meiva_harness=_meiva_harness_profile(profile.harness),
        model=model,
        reasoning_effort=(
            profile.reasoning_effort if reasoning_effort is None else reasoning_effort
        ),
        fork_origin=fork_origin,
    )


def _meiva_harness_profile(harness: Harness) -> MeivaHarnessProfile | None:
    if harness is not Harness.MEIVA:
        return None
    return MeivaHarnessProfile(delivery="prefix")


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


@dataclass(frozen=True, slots=True)
class ManagedBirthState:
    config: NodeConfig
    profiles: tuple[ChatBirthConfig, ...]
    registry: HostRegistry

    @property
    def home(self) -> Path:
        return self.registry.home

    def open_root(self, root: Path) -> Path:
        return open_workspace_root(
            root, home=self.home, workspaces=tuple(self.registry.workspaces.values())
        )

    def check(self) -> None:
        """Raises while no Agent can be born here for want of a directory for its workspace."""
        for root in {profile.workspace_root for profile in self.profiles}:
            _ = self.open_root(root)


def prepare_managed_birth(
    config: NodeConfig,
    *,
    registry: HostRegistry,
    meiva_home: Path,
) -> ManagedBirthState | None:
    if not config.enable_sdk:
        return None
    profiles = build_local_birth_profiles(config, meiva_home=meiva_home)
    if not profiles:
        return None
    return ManagedBirthState(config, profiles, registry)


class ManagedBirthService:
    def __init__(
        self,
        state: ManagedBirthState,
        writes: HostLocalWrites,
        fleet: FleetAliasStore,
        alias_at_birth: Callable[[UUID], Awaitable[int | None]],
        now: Callable[[], datetime],
        allocate: Callable[[], UUID],
        register: Callable[[AgentConfig], Awaitable[None]],
        stopping: asyncio.Event,
        *,
        active: Set[UUID] | None = None,
        peer_nodes: frozenset[str] = frozenset(),
        check_model: CheckModel | None = None,
        current_harness: Callable[[UUID], Harness | None] | None = None,
    ) -> None:
        self._check_model, self._current_harness = check_model, current_harness
        self._state, self._writes, self._now = state, writes, now
        self._allocate, self._register, self._stopping = allocate, register, stopping
        self._serial = asyncio.Lock()
        self._active = active
        self._peer_nodes = peer_nodes
        self._fleet, self._alias_at_birth = fleet, alias_at_birth

    def resolve_host(self, target: str | None) -> str:
        return resolve_target_machine(
            target, local_node=self._state.config.node, other_hosts=self._peer_nodes
        )

    def _is_authorized_parent(self, parent: UUID) -> bool:
        hosted = self._writes.read_hosted((parent,)).get(parent)
        return (
            hosted is not None
            and hosted.active
            and (self._active is None or parent in self._active)
        )

    def _require_authorized_parent(self, parent: UUID) -> None:
        if not self._is_authorized_parent(parent):
            raise PrincipalNotAuthorizedError("Caller has no active managed child birth grant")

    def _require_active_profiles(self) -> tuple[ChatBirthConfig, ...]:
        if self._stopping.is_set():
            raise RuntimeError("Host is stopping")
        if not self._state.profiles:
            raise RuntimeError(
                "Local child birth is unavailable: no local child birth harnesses are configured"
            )
        return self._state.profiles

    def _active_profiles(self) -> tuple[ChatBirthConfig, ...]:
        if self._stopping.is_set():
            return ()
        return self._state.profiles

    def _parent_profiles(self, parent: UUID) -> tuple[ChatBirthConfig, ...]:
        if not self._is_authorized_parent(parent):
            return ()
        return self._active_profiles()

    def allows_parent(self, parent: UUID) -> bool:
        return bool(self._parent_profiles(parent))

    def with_harness(self, parent: UUID, request: SpawnAgent) -> SpawnAgent:
        """A spawn that names no harness runs on the one its parent runs on now.

        The parent's own host resolves it; a caller no host runs gets the built-in harness."""
        if request.harness is not None:
            return request
        harness = None if self._current_harness is None else self._current_harness(parent)
        if harness is None:
            hosted = self._writes.read_hosted((parent,)).get(parent)
            harness = DEFAULT_HARNESS if hosted is None else hosted.harness
        return request.model_copy(update={"harness": harness})

    def authorize_remote_spawn(self, parent: UUID, request: SpawnAgent) -> SpawnAgent:
        """The request to send to another host, once this one has admitted its parent."""
        self._require_authorized_parent(parent)
        _ = self._require_active_profiles()
        _require_spawn_text(request)
        return self.with_harness(parent, request)

    def _select_profile(
        self, parent: UUID, request: SpawnAgent, *, remote: bool = False
    ) -> ChatBirthConfig:
        if not remote:
            self._require_authorized_parent(parent)
        choices = self._require_active_profiles()
        if self.resolve_host(request.machine) != self._state.config.node:
            raise ValueError("Child birth differs from its approved local scope")
        _require_spawn_text(request)
        harness = self.with_harness(parent, request).harness or DEFAULT_HARNESS
        return select_birth_profile(choices, harness, node=self._state.config.node)

    def _prepare_entry(
        self,
        *,
        profile: ChatBirthConfig,
        parent: UUID | None,
        model: str | None,
        reasoning_effort: str | None,
        label: str | None,
        display_to_user: bool,
        runner: Runner = Runner.HOST,
        fork_origin: ForkOrigin | None = None,
        agent: UUID | None = None,
    ) -> PreparedBirth:
        _ = require_executable(profile.executable)
        agent_id = parse_agent_uuid(self._allocate() if agent is None else agent)
        workspace_root = self._state.open_root(profile.workspace_root)
        workspace = _create_workspace(workspace_root, agent_id, managed=True)
        try:
            entry = _managed_entry(
                agent=agent_id,
                workspace=workspace,
                profile=profile,
                model=model,
                reasoning_effort=reasoning_effort,
                parent=parent,
                label=label,
                display_to_user=display_to_user,
                runner=runner,
                fork_origin=fork_origin,
            )
        except BaseException:
            _discard_birth_workspace(workspace)
            raise
        return PreparedBirth(agent_id, workspace, entry)

    def allocate_agent(self) -> UUID:
        return parse_agent_uuid(self._allocate())

    async def create_fork_agent(
        self,
        *,
        agent: UUID,
        harness: Harness,
        model: str,
        reasoning_effort: str | None,
        parent: UUID | None,
        label: str | None,
        display_to_user: bool,
        fork_origin: ForkOrigin,
        prepare_state: Callable[[AgentConfig], None] | None = None,
        cleanup_state: Callable[[AgentConfig], None] | None = None,
        after_register: Callable[[AgentConfig, int | None], None] | None = None,
    ) -> tuple[AgentConfig, int | None]:
        choices = self._require_active_profiles()
        profile = select_birth_profile(choices, harness, node=self._state.config.node)

        async def commit() -> tuple[AgentConfig, int | None]:
            def prepare() -> PreparedBirth:
                prepared = self._prepare_entry(
                    profile=profile,
                    parent=parent,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    label=label,
                    display_to_user=display_to_user,
                    fork_origin=fork_origin,
                    agent=agent,
                )
                if prepare_state is not None:
                    prepare_state(prepared.entry)
                return prepared

            entry, alias = await self._commit_prepared_birth(prepare, discard_state=cleanup_state)
            if after_register is not None:
                await self._store_first_messages(entry.agent, partial(after_register, entry, alias))
            return entry, alias

        return await self._run_serialized_birth(commit)

    def _prepare_child(self, parent: UUID, request: SpawnAgent, *, remote: bool) -> PreparedBirth:
        profile = self._select_profile(parent, request, remote=remote)
        return self._prepare_entry(
            profile=profile,
            parent=parent,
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
        profile = select_birth_profile(choices, harness, node=self._state.config.node)
        return self._prepare_entry(
            profile=profile,
            parent=None,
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
            model=None,
            reasoning_effort=None,
            label=label,
            display_to_user=True,
            runner=Runner.BRIDGE,
        )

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

    async def _commit_prepared_birth(
        self,
        prepare: Callable[[], PreparedBirth],
        bind: BindSession | None = None,
        discard_state: Callable[[AgentConfig], None] | None = None,
    ) -> tuple[AgentConfig, int | None]:
        """Register the new Agent and name it when this host can; a birth never waits."""
        entry = await asyncio.to_thread(
            lambda: _register_birth(self._state.registry, prepare(), bind, discard_state)
        )
        try:
            await self._register(entry)
        except Exception as error:
            raise UnfinishedBirthError(entry.agent, str(error)) from error
        if not entry.display_to_user:
            return entry, self._fleet.alias(entry.agent)
        try:
            return entry, await self._alias_at_birth(entry.agent)
        except Exception as error:
            # It waits for an alias like any Agent without one, and still gets its first messages.
            _log.warning("Agent %s got no alias at its birth: %s", entry.agent, error)
            return entry, None

    async def _store_first_messages(self, agent: UUID, store: Callable[[], object]) -> None:
        try:
            _ = await asyncio.to_thread(store)
        except Exception as error:
            raise UnfinishedBirthError(
                agent,
                f"agent {agent} was created on Host {self._state.config.node} and runs, but its "
                f"first messages were not all stored: {error}. Send it a message instead of "
                "creating it again.",
            ) from error

    async def _commit_child(
        self,
        parent: UUID,
        request: SpawnAgent,
        *,
        remote: bool,
    ) -> tuple[AgentConfig, int | None]:
        if request.model is None:
            raise ValueError("Child birth requires model")
        profile = await asyncio.to_thread(self._select_profile, parent, request, remote=remote)
        model, effort = await self._checked_model(
            profile.harness, request.model, request.reasoning_effort
        )
        checked = request.model_copy(
            update={"harness": profile.harness, "model": model, "reasoning_effort": effort}
        )

        async def commit() -> tuple[AgentConfig, int | None]:
            entry, alias = await self._commit_prepared_birth(
                lambda: self._prepare_child(parent, checked, remote=remote)
            )
            if request.prompt is not None:
                prompt = InboundRequest(
                    entry.agent,
                    OriginPrincipal(f"agent:{parent}"),
                    OperationKey(f"birth-prompt:{entry.agent}"),
                    InboxKind.PEER,
                    request.prompt,
                )
                await self._store_first_messages(entry.agent, partial(self._writes.accept, prompt))
            return entry, alias

        return await self._run_serialized_birth(commit)

    async def _checked_model(
        self, harness: Harness, model: str, effort: str | None
    ) -> tuple[str, str | None]:
        if self._check_model is None:
            return model, effort
        return await self._check_model(harness, model, effort)

    async def create_user_agent(
        self,
        *,
        harness: Harness,
        model: str,
        reasoning_effort: str | None,
        label: str | None,
    ) -> tuple[AgentConfig, int | None]:
        cleaned_label = label.strip() if label is not None else ""
        resolved_label = cleaned_label or None
        checked, effort = await self._checked_model(harness, model, reasoning_effort)

        async def commit() -> tuple[AgentConfig, int | None]:
            return await self._commit_prepared_birth(
                lambda: self._prepare_user_agent(
                    harness=harness,
                    model=checked,
                    reasoning_effort=effort,
                    label=resolved_label,
                )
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
                lambda: self._prepare_bridge_agent(harness, label), bind
            )
            return entry.agent, True

        return await self._run_serialized_birth(commit)

    async def create_child(self, parent: UUID, request: SpawnAgent) -> tuple[UUID, int | None]:
        entry, alias = await self._commit_child(parent, request, remote=False)
        return entry.agent, alias

    async def create_external_child(
        self, request: SpawnAgent, *, spawner: UUID
    ) -> tuple[UUID, int | None]:
        entry, alias = await self._commit_child(spawner, request, remote=True)
        return entry.agent, alias

    async def create_remote_child(
        self,
        parent: UUID,
        request: SpawnAgent,
    ) -> tuple[UUID, int | None]:
        entry, alias = await self._commit_child(parent, request, remote=True)
        return entry.agent, alias


def _require_spawn_text(request: SpawnAgent) -> None:
    # The prompt becomes a message only after the birth, which is too late to refuse it.
    if request.prompt is not None:
        InboundRequest.require_content(request.prompt)
    if request.model is None or request.label is None:
        raise ValueError("Child birth requires model and label")
    if not request.model.strip() or not request.label.strip():
        raise ValueError("Child birth has invalid model or label")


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
