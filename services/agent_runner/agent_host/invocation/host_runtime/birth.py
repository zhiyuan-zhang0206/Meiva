# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md

import argparse
import asyncio
import os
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
from typing import Annotated, Literal
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import Field

from base.agents.inbox.host_write import (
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
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import (
    LinkKind,
    PlacementLink,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    body_digest,
    canonical_json,
)
from base.cluster.authority.peer_contract.wire import (
    decode_membership_document,
    decode_placement_link,
)
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.atomic_io import fsync_parent, write_text_atomic
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

from .config import (
    AgentConfig,
    ChatBirthConfig,
    HexKey,
    ManagedBirthFacts,
    NodeConfig,
    RouteConfig,
    SignedDocument,
    StrictJSON,
    read_config,
    read_node_key,
    require_directory,
    require_external_directory,
)
from .provider_settings import (
    build_local_birth_profiles,
    resolve_target_machine,
    select_birth_profile,
)
from .provision import require_membership_prefix, verify_configured_membership


class BirthWorkspace(StrictJSON):
    path: Path
    device: int
    inode: int


class BirthIntent(StrictJSON):
    cluster: str
    node: str
    config: Path
    workspace_root: Path
    operation_key: str
    model: Annotated[str, Field(min_length=1)] | None
    harness: Literal[Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY] | None = None
    managed: ManagedBirthFacts | None = None
    prompt: str | None = None
    profile_sha256: HexKey | None = None
    reasoning_effort: str | None = None


class BirthReservation(StrictJSON):
    intent: BirthIntent
    agent: UUID
    workspace: BirthWorkspace | None = None
    placement: SignedDocument | None = None


class BirthReceipt(StrictJSON):
    workspace: Path
    route: RouteConfig


@dataclass(frozen=True, slots=True)
class BirthRequest:
    home: Path
    config: Path
    workspace_root: Path
    operation_key: OperationKey
    key_file: Path
    model: str | None
    managed: ManagedBirthFacts | None = None
    prompt: str | None = None
    profile: ChatBirthConfig | None = None
    reasoning_effort: str | None = None


def configure_birth(
    request: BirthRequest,
    *,
    allocate_agent: Callable[[], UUID],
    write_json: Callable[[Path, str], None],
    owner_uid: int | None = None,
) -> BirthReceipt:
    home = require_directory(request.home)
    lock = HeldInstanceLock(home)
    try:
        return _configure_birth(
            request, lock.claim_host_home(), allocate_agent, write_json, owner_uid=owner_uid
        )
    finally:
        lock.close()


def _configure_birth(
    request: BirthRequest,
    home: Path,
    allocate_agent: Callable[[], UUID],
    write_json: Callable[[Path, str], None],
    *,
    owner_uid: int | None,
) -> BirthReceipt:
    config = read_config(request.config, home=home)
    workspace_root = require_external_directory(request.workspace_root, home=home)
    creation = BirthIntent(
        cluster=config.cluster,
        node=config.node,
        config=request.config.resolve(strict=True),
        workspace_root=workspace_root,
        operation_key=request.operation_key.value,
        model=request.model,
        harness=None if request.profile is None else request.profile.harness,
        managed=request.managed,
        prompt=request.prompt,
        reasoning_effort=request.reasoning_effort,
    )
    signer = _enrolled_signer(config, request.key_file, home=home, owner_uid=owner_uid)
    journal = _journal_path(home, request.operation_key)
    intent = _reserve_identity(journal, creation, allocate_agent, write_json)
    reservation = _reserve_workspace(journal, intent, signer, write_json)
    agent = _new_agent(reservation, request.profile)
    profiles = [entry for entry in config.agents if entry.agent == agent.agent]
    if profiles and profiles != [agent]:
        raise ValueError("birth identity is already configured with different settings")
    if not profiles:
        document = agent.placement[0]
        if signer.sign(document.payload.encode()).hex() != document.signature:
            raise PeerContractError("the reserved birth proof no longer uses the enrolled key")
        updated = NodeConfig.model_validate(
            {**config.model_dump(exclude_unset=True), "agents": [*config.agents, agent]}
        )
        write_json(creation.config, updated.model_dump_json(indent=2, exclude_unset=True) + "\n")
    return BirthReceipt(
        workspace=agent.workspace,
        route=RouteConfig(agent=agent.agent, placement=agent.placement),
    )


def _enrolled_signer(
    config: NodeConfig, key_file: Path, *, home: Path, owner_uid: int | None
) -> Ed25519PrivateKey:
    log = MembershipLog(config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest)
    documents = tuple(decode_membership_document(*item.evidence()) for item in config.membership)
    trust = verify_configured_membership(log, documents)
    state_dir = home / "state"
    database = state_dir / "host.db"
    if not database.is_file():
        database = state_dir / "node.db"
    if database.resolve() != database:
        raise ValueError("node membership database must belong to the locked home")
    if database.is_file():
        with read_transaction(database, timeout_s=5) as conn:
            _ = require_membership_prefix(log.read(conn), documents)
    peer = config.peer
    if peer is not None and peer.node_key_home is not None and key_file == peer.node_key_file:
        if owner_uid is None:
            raise ValueError("External birth signer requires the node process identity")
        key = peer.read_enrolled_key(home=home, owner_uid=owner_uid)
    else:
        key = read_node_key(key_file, home=home)
    signer = Ed25519PrivateKey.from_private_bytes(key)
    if signer.public_key().public_bytes_raw() != trust.require_active(config.node):
        raise PeerContractError("node private key does not match the configured local member")
    return signer


def _journal_path(home: Path, key: OperationKey) -> Path:
    path = home / "state" / "births" / (body_digest(key.value.encode()) + ".json")
    if path.resolve() != path:
        raise ValueError("birth reservation must belong to the locked home")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fsync_parent(path.parent)
    fsync_parent(path.parent.parent)
    return path


def _reserve_identity(
    journal: Path,
    expected: BirthIntent,
    allocate: Callable[[], UUID],
    write_json: Callable[[Path, str], None],
) -> BirthReservation:
    if journal.exists():
        reservation = BirthReservation.model_validate_json(journal.read_bytes())
        if reservation.intent != expected:
            raise OperationKeyConflictError(
                "birth operation key already identifies a different creation"
            )
        _ = parse_agent_uuid(reservation.agent)
        return reservation
    initial = BirthReservation(intent=expected, agent=parse_agent_uuid(allocate()))
    write_json(journal, initial.model_dump_json())
    return initial


def _reserve_workspace(
    journal: Path,
    reservation: BirthReservation,
    signer: Ed25519PrivateKey,
    write_json: Callable[[Path, str], None],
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
        placement=_sign_placement(reservation, signer),
    )
    write_json(journal, completed.model_dump_json())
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


def _sign_placement(reservation: BirthReservation, signer: Ed25519PrivateKey) -> SignedDocument:
    payload = _unsigned_placement(reservation).signing_bytes()
    return SignedDocument(payload=payload.decode("ascii"), signature=signer.sign(payload).hex())


def _unsigned_placement(reservation: BirthReservation) -> PlacementLink:
    intent = reservation.intent
    return PlacementLink(
        cluster_id=intent.cluster,
        agent=reservation.agent,
        generation=0,
        host_node=intent.node,
        kind=LinkKind.BIRTH,
        previous_digest=None,
        signer=intent.node,
        signature=b"",
    )


def _new_agent(
    reservation: BirthReservation, profile: ChatBirthConfig | None = None
) -> AgentConfig:
    space, document = reservation.workspace, reservation.placement
    if space is None or document is None:
        raise ValueError("birth has no committed workspace and placement reservation")
    persisted = decode_placement_link(*document.evidence())
    if persisted.signing_bytes() != _unsigned_placement(reservation).signing_bytes():
        raise PeerContractError("reserved Agent placement does not match its birth intent")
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
            sdk_disable=profile.sdk_disable,
            placement=[document],
            managed_birth=intent.managed,
        )
    return AgentConfig(
        agent=reservation.agent,
        workspace=space.path,
        activate=True,
        model=intent.model,
        placement=[document],
    )


def fresh_agent(clock: Clock) -> UUID:
    return build_agent_uuid(
        timestamp_ms=int(clock.now().timestamp() * 1_000), random_bytes=secrets.token_bytes(10)
    )


def _fresh_workspace(root: Path, agent: UUID) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"{agent}-", dir=root))


def _write_json(path: Path, body: str) -> None:
    write_text_atomic(path, body, encoding="utf-8", mode=0o600, sync_parent=True)


def _read_managed_children(
    config: NodeConfig,
    state: Path,
    profiles: Mapping[Harness, ChatBirthConfig],
    home: Path,
) -> tuple[AgentConfig, ...]:
    if not state.exists():
        return ()
    stored = read_config(state, home=home)
    if (
        stored.cluster != config.cluster
        or stored.node != config.node
        or stored.genesis_digest != config.genesis_digest
    ):
        raise PeerContractError("Managed birth state belongs to another profile")
    children = tuple(entry for entry in stored.agents if entry.managed_birth is not None)
    for entry in children:
        _require_managed_reservation(config, state, profiles, home, entry)
    return children


def _require_managed_reservation(
    config: NodeConfig,
    state: Path,
    profiles: Mapping[Harness, ChatBirthConfig],
    home: Path,
    entry: AgentConfig,
) -> None:
    facts = entry.managed_birth
    if facts is None:
        raise PeerContractError("Managed birth facts are absent")
    journal = home / "state" / "births" / f"{facts.receipt}.json"
    if journal.resolve() != journal or not journal.is_file():
        raise PeerContractError("Managed birth lacks its durable reservation")
    info = journal.stat(follow_symlinks=False)
    if (
        info.st_uid != home.stat().st_uid
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
        or info.st_size > 512 * 1024
    ):
        raise PeerContractError("Managed birth reservation is not a private bounded file")
    reservation = BirthReservation.model_validate_json(journal.read_bytes())
    intent = reservation.intent
    profile = profiles.get(entry.harness)
    if profile is None:
        raise PeerContractError("Managed child harness is not configured on this node")
    if (
        body_digest(intent.operation_key.encode()) != facts.receipt
        or (intent.cluster, intent.node, intent.config) != (config.cluster, config.node, state)
        or reservation.workspace
        != _workspace_evidence(entry.workspace, root=profile.workspace_root)
        or _new_agent(reservation, profile) != entry
    ):
        raise PeerContractError("Managed birth differs from its durable reservation")


@dataclass(frozen=True, slots=True)
class ManagedBirthState:
    config: NodeConfig
    profiles: tuple[ChatBirthConfig, ...]
    path: Path
    home: Path
    sign: Callable[[bytes], bytes]
    owner_uid: int


def prepare_managed_birth(
    config: NodeConfig,
    *,
    home: Path,
    uid: int,
    user_home: Path,
) -> ManagedBirthState | None:
    if any(entry.managed_birth is not None for entry in config.agents):
        raise ValueError("Managed births must belong to the private runtime state")
    if not config.enable_sdk:
        return None
    profiles = build_local_birth_profiles(config, home=home, user_home=user_home)
    if not profiles:
        return None
    log = MembershipLog(config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest)
    _ = verify_configured_membership(
        log, tuple(decode_membership_document(*item.evidence()) for item in config.membership)
    )
    by_harness = {profile.harness: profile for profile in profiles}
    signing_paths = dict.fromkeys(profile.node_key_file for profile in profiles)
    signers = [
        _enrolled_signer(config, key_file, home=home, owner_uid=uid) for key_file in signing_paths
    ]
    state = home / "state" / "managed-chat-births.json"
    if state.resolve() != state:
        raise PeerContractError("Managed birth state must be local to the Owner")
    children = _read_managed_children(config, state, by_harness, home)
    combined = NodeConfig.model_validate(
        {**config.model_dump(exclude_unset=True), "agents": [*config.agents, *children]}
    )
    state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_json(state, combined.model_dump_json(indent=2, exclude_unset=True) + "\n")
    return ManagedBirthState(combined, profiles, state, home, signers[0].sign, uid)


type BirthCallerScope = Callable[[], AbstractContextManager[None]]


class ManagedBirthService:
    def __init__(
        self,
        state: ManagedBirthState,
        writes: HostLocalWrites,
        trust: ClusterTrust,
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
        numbering = trust.revision.agent_numbering
        self._numbers = (
            None if numbering is None else AgentNumberStore(state.config.node, numbering)
        )
        if self._numbers is not None:
            config = state.config.legacy_aliases
            self._numbers.validate_cut(aliases, None if config is None else config.source_sha256)
            with self._number_write() as conn:
                self._numbers.initialize(conn)
                for entry in state.config.agents:
                    facts = entry.managed_birth
                    if facts is not None and facts.alias != self._numbers.number(conn, entry.agent):
                        raise PeerContractError("Managed birth has no matching number reservation")

    def _number_write(self) -> AbstractContextManager[Connection]:
        node = self._writes.node
        return write_transaction(node.node_database, darwin=node.darwin, timeout_s=node.timeout_s)

    def lookup(self, alias: int) -> UUID | None:
        if self._numbers is None:
            return None
        node = self._writes.node
        with read_transaction(node.node_database, timeout_s=node.timeout_s) as conn:
            return self._numbers.agent(conn, alias)

    def number(self, agent: UUID) -> int | None:
        if self._numbers is None:
            return None
        node = self._writes.node
        with read_transaction(node.node_database, timeout_s=node.timeout_s) as conn:
            return self._numbers.number(conn, agent)

    def resolve_machine(self, machine: str | None) -> str:
        peer = self._state.config.peer
        peers: frozenset[str] = frozenset(peer.endpoints) if peer is not None else frozenset()
        return resolve_target_machine(machine, local_node=self._state.config.node, peer_nodes=peers)

    def record_remote_alias(self, agent: UUID, alias: int) -> None:
        if self._numbers is None:
            raise PeerContractError("Managed birth has no Agent number slot")
        with self._number_write() as conn:
            self._numbers.record_remote(conn, agent, alias)

    def remote_agents(self) -> tuple[UUID, ...]:
        if self._numbers is None:
            return ()
        node = self._writes.node
        with read_transaction(node.node_database, timeout_s=node.timeout_s) as conn:
            return self._numbers.remote_agents(conn)

    def _active_profiles(self) -> tuple[ChatBirthConfig, ...]:
        if self._numbers is None or self._stopping.is_set():
            return ()
        return self._state.profiles

    def _parent_profiles(self, parent: UUID) -> tuple[ChatBirthConfig, ...]:
        entry = self._entries.get(parent)
        if (
            entry is None
            or not entry.activate
            or entry.directory_only
            or (self._active is not None and parent not in self._active)
            or any(item in ("agents", "agents.spawn") for item in entry.sdk_disable)
        ):
            return ()
        return self._active_profiles()

    def allows_parent(self, parent: UUID) -> bool:
        return bool(self._parent_profiles(parent))

    def authorize_remote_spawn(self, parent: UUID, request: SpawnAgent) -> str:
        if not self._parent_profiles(parent):
            raise PrincipalNotAuthorizedError("Caller has no active managed child birth grant")
        _require_spawn_text(request)
        return self.resolve_machine(request.machine)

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
        if self.resolve_machine(request.machine) != self._state.config.node:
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
            result = _configure_birth(
                BirthRequest(
                    state.home,
                    state.path,
                    profile.workspace_root,
                    scoped_key,
                    profile.node_key_file,
                    request.model,
                    facts,
                    request.prompt,
                    profile,
                    effort,
                ),
                state.home,
                lambda: reserved.agent,
                _write_json,
                owner_uid=state.owner_uid,
            )
            if result.route.agent != reserved.agent:
                raise PeerContractError(
                    "Birth reservation and Agent number identify different UUIDs"
                )
            return next(
                entry
                for entry in read_config(state.path, home=state.home).agents
                if entry.agent == reserved.agent
            )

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
                origin = OriginPrincipal("external:mcp" if parent is None else f"agent:{parent}")
                _ = await asyncio.to_thread(
                    self._writes.accept,
                    InboundRequest(
                        entry.agent,
                        0,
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
                raise RuntimeError("Owner is stopping")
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
    ) -> tuple[UUID, int, tuple[PlacementLink, ...]]:
        if parent_alias is not None:
            await asyncio.to_thread(self.record_remote_alias, parent, parent_alias)
        entry, alias = await self._commit_child(parent, request, scope, remote=True)
        return entry.agent, alias, tuple(entry.chain())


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
    node_key_file: Path
    operation_key: str
    model: str | None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Configure a fresh host-local Agent while the node is stopped."
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--workspace-root", type=Path, required=True)
    _ = parser.add_argument("--node-key-file", type=Path, required=True)
    _ = parser.add_argument("--operation-key", required=True)
    _ = parser.add_argument("--model", default=None)
    args = _Arguments()
    _ = parser.parse_args(namespace=args)
    clock = Clock(
        ClockConfig(timezone="UTC", authoritative_timezone="UTC", message_timestamp_weekday=False),
        timers=SYSTEM_TIMERS,
    )
    receipt = configure_birth(
        BirthRequest(
            args.home,
            args.config,
            args.workspace_root,
            OperationKey(args.operation_key),
            args.node_key_file,
            args.model,
        ),
        allocate_agent=lambda: fresh_agent(clock),
        write_json=_write_json,
        owner_uid=os.geteuid(),
    )
    _ = sys.stdout.write(receipt.model_dump_json() + "\n")


if __name__ == "__main__":
    main()
