# meiva:link services/agent_runner/agent_host/lifecycle/docs/owner-local.md

import argparse
import asyncio
import secrets
import stat
import sys
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Annotated, Literal
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import UUID7, AwareDatetime, Field, model_validator

from base.agents.inbox.owner_write import (
    InboundRequest,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from base.agents.incarnation.identity import build_agent_uuid, parse_agent_uuid
from base.agents.incarnation.owner_sdk import SpawnAgent
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.cluster.authority.peer_contract.agent_numbers import AgentNumberStore
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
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
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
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
    require_executable,
    require_external_directory,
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
    managed: ManagedBirthFacts | None = None
    prompt: str | None = None
    profile_sha256: HexKey | None = None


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


def configure_birth(
    request: BirthRequest,
    *,
    allocate_agent: Callable[[], UUID],
    write_json: Callable[[Path, str], None],
) -> BirthReceipt:
    home = require_directory(request.home)
    lock = HeldInstanceLock(home)
    try:
        return _configure_birth(request, lock.claim_owner_home(), allocate_agent, write_json)
    finally:
        lock.close()


def _configure_birth(
    request: BirthRequest,
    home: Path,
    allocate_agent: Callable[[], UUID],
    write_json: Callable[[Path, str], None],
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
        managed=request.managed,
        prompt=request.prompt,
        profile_sha256=(
            None if request.managed is None else managed_profile_digest(config.chat_birth)
        ),
    )
    signer = _enrolled_signer(config, request.key_file, home=home)
    journal = _journal_path(home, request.operation_key)
    intent = _reserve_identity(journal, creation, allocate_agent, write_json)
    reservation = _reserve_workspace(journal, intent, signer, write_json)
    agent = _new_agent(reservation, config.chat_birth)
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


def _enrolled_signer(config: NodeConfig, key_file: Path, *, home: Path) -> Ed25519PrivateKey:
    log = MembershipLog(config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest)
    documents = tuple(decode_membership_document(*item.evidence()) for item in config.membership)
    trust = verify_configured_membership(log, documents)
    database = home / "state" / "node.db"
    if database.resolve() != database:
        raise ValueError("node membership database must belong to the locked home")
    if database.is_file():
        with read_transaction(database, timeout_s=5) as conn:
            _ = require_membership_prefix(log.read(conn), documents)
    signer = Ed25519PrivateKey.from_private_bytes(read_node_key(key_file, home=home))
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
        owner_node=intent.node,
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
        if profile is None or intent.profile_sha256 != managed_profile_digest(profile):
            raise PeerContractError("Managed birth requires its original provider profile")
        return AgentConfig(
            agent=reservation.agent,
            workspace=space.path,
            activate=True,
            harness=profile.harness,
            model=profile.model,
            reasoning_effort=profile.reasoning_effort,
            provider_home=profile.provider_home,
            codex_workspace_tools=profile.codex_workspace_tools,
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


class ManagedChatPermit(StrictJSON):
    domain: Literal["meiva.managed-chat-birth-permit.v1"]
    cluster: str
    genesis_digest: HexKey
    node: str
    node_public_key: HexKey
    deployment: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    profile_sha256: HexKey
    generation: Literal[0]
    kind: Literal[LinkKind.BIRTH]
    not_before: AwareDatetime
    expires_at: AwareDatetime
    actions: Annotated[tuple[Literal["submit", "stop"], ...], Field(min_length=1, max_length=2)]
    sdk_parents: tuple[UUID7, ...] = ()

    @model_validator(mode="after")
    def bounded_scope(self) -> "ManagedChatPermit":
        if (
            self.expires_at <= self.not_before
            or len(self.actions) != len(set(self.actions))
            or len(self.sdk_parents) != len(set(self.sdk_parents))
        ):
            raise ValueError("Managed birth permit has invalid lifetime or duplicate authority")
        return self

    def signing_bytes(self) -> bytes:
        return canonical_json(self.model_dump(mode="json", exclude_defaults=True))


def managed_profile_digest(profile: ChatBirthConfig | None) -> str:
    if profile is None:
        raise PeerContractError("Managed birth has no provider profile")
    optional: set[str] = set()
    if profile.label is None:
        optional.add("label")
    if profile.reasoning_effort is None:
        optional.add("reasoning_effort")
    if not profile.codex_workspace_tools:
        optional.add("codex_workspace_tools")
    return body_digest(canonical_json(profile.model_dump(mode="json", exclude=optional)))


def _verify_managed_permit(
    config: NodeConfig,
    profile: ChatBirthConfig,
    trust: ClusterTrust,
    deployment: str | None,
) -> ManagedChatPermit:
    document = config.chat_birth_permit
    if document is None:
        raise PeerContractError("Managed birth requires an operator-signed permit")
    payload, signature = document.evidence()
    permit = ManagedChatPermit.model_validate_json(payload)
    if (
        payload != permit.signing_bytes()
        or not verify_ed25519(trust.operator_key, payload, signature)
        or (
            permit.cluster,
            permit.genesis_digest,
            permit.node,
            permit.node_public_key,
            permit.deployment,
            permit.profile_sha256,
        )
        != (
            config.cluster,
            config.genesis_digest,
            config.node,
            trust.require_active(config.node).hex(),
            deployment,
            managed_profile_digest(profile),
        )
    ):
        raise PeerContractError(
            "Managed birth permit differs from the enrolled deployment and profile"
        )
    return permit


def _managed_workspace(profile: ChatBirthConfig, home: Path, uid: int) -> None:
    for directory in (profile.workspace_root, profile.provider_home):
        if require_external_directory(directory, home=home) != directory:
            raise PeerContractError("Managed birth directories must be canonical")
        info = directory.stat()
        if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
            raise PeerContractError("Managed birth directories must be service-owned and private")
    if (
        require_executable(profile.executable) != profile.executable
        or profile.provider_home.is_relative_to(profile.workspace_root)
        or profile.workspace_root.is_relative_to(profile.provider_home)
    ):
        raise PeerContractError("Managed birth executable and workspace profile are inconsistent")


def _read_managed_children(
    config: NodeConfig,
    state: Path,
    profile: ChatBirthConfig,
    home: Path,
) -> tuple[AgentConfig, ...]:
    if not state.exists():
        return ()
    stored = read_config(state, home=home)
    if (
        stored.cluster != config.cluster
        or stored.node != config.node
        or stored.genesis_digest != config.genesis_digest
        or stored.chat_birth != profile
    ):
        raise PeerContractError("Managed birth state belongs to another profile")
    children = tuple(entry for entry in stored.agents if entry.managed_birth is not None)
    for entry in children:
        _require_managed_reservation(config, state, profile, home, entry)
    return children


def _require_managed_reservation(
    config: NodeConfig, state: Path, profile: ChatBirthConfig, home: Path, entry: AgentConfig
) -> None:
    facts = entry.managed_birth
    if facts is None:
        raise PeerContractError("Managed birth facts are absent")
    journal = home / "state" / "births" / f"{facts.receipt}.json"
    if journal.resolve() != journal or not journal.is_file():
        raise PeerContractError("Managed birth lacks its durable reservation")
    info = journal.stat(follow_symlinks=False)
    if (
        info.st_uid != profile.workspace_root.stat().st_uid
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
        or info.st_size > 512 * 1024
    ):
        raise PeerContractError("Managed birth reservation is not a private bounded file")
    reservation = BirthReservation.model_validate_json(journal.read_bytes())
    intent = reservation.intent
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
    profile: ChatBirthConfig
    permit: ManagedChatPermit
    path: Path
    home: Path
    sign: Callable[[bytes], bytes]


def prepare_managed_birth(
    config: NodeConfig,
    *,
    home: Path,
    uid: int,
    deployment: str | None,
) -> ManagedBirthState | None:
    if any(entry.managed_birth is not None for entry in config.agents):
        raise ValueError("Managed births must belong to the private runtime state")
    profile = config.chat_birth
    if profile is None:
        if config.chat_birth_permit is not None:
            raise PeerContractError("Managed birth permit has no provider profile")
        return None
    _managed_workspace(profile, home, uid)
    executable = {
        Harness.CLAUDE_CODE: config.claude,
        Harness.CODEX: config.codex,
        Harness.ANTIGRAVITY: config.antigravity,
    }[profile.harness]
    if executable != profile.executable:
        raise PeerContractError("Managed birth executable differs from the normal provider")
    signer = _enrolled_signer(config, profile.node_key_file, home=home)
    log = MembershipLog(config.cluster, bytes.fromhex(config.operator_key), config.genesis_digest)
    trust = verify_configured_membership(
        log, tuple(decode_membership_document(*item.evidence()) for item in config.membership)
    )
    permit = _verify_managed_permit(config, profile, trust, deployment)
    state = home / "state" / "managed-chat-births.json"
    if state.resolve() != state:
        raise PeerContractError("Managed birth state must be local to the Owner")
    children = _read_managed_children(config, state, profile, home)
    combined = NodeConfig.model_validate(
        {**config.model_dump(exclude_unset=True), "agents": [*config.agents, *children]}
    )
    for entry in children:
        executable, provider_home = combined.provider_for(entry)
        if (executable, provider_home) != (profile.executable, profile.provider_home):
            raise PeerContractError("Managed birth provider differs from its approved profile")
    state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_json(state, combined.model_dump_json(indent=2, exclude_unset=True) + "\n")
    return ManagedBirthState(combined, profile, permit, state, home, signer.sign)


type BirthCallerScope = Callable[[], AbstractContextManager[None]]


class ManagedBirthService:
    def __init__(
        self,
        state: ManagedBirthState,
        writes: OwnerLocalWrites,
        trust: ClusterTrust,
        aliases: LegacyAgentAliases | None,
        now: Callable[[], datetime],
        allocate: Callable[[], UUID],
        register: Callable[[AgentConfig], Awaitable[None]],
        stopping: asyncio.Event,
    ) -> None:
        self._state, self._writes, self._now = state, writes, now
        self._allocate, self._register, self._stopping = allocate, register, stopping
        self._serial = asyncio.Lock()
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

    def allows_parent(self, parent: UUID) -> bool:
        permit = self._state.permit
        return (
            self._numbers is not None
            and parent in permit.sdk_parents
            and permit.not_before <= self._now() < permit.expires_at
            and not self._stopping.is_set()
        )

    def _check_request(self, parent: UUID, request: SpawnAgent) -> None:
        if not self.allows_parent(parent):
            raise PrincipalNotAuthorizedError("Caller has no active managed child birth grant")
        state = self._state
        profile = state.profile
        if (
            request.machine not in (None, state.config.node)
            or request.harness not in (None, profile.harness)
            or request.model not in (None, profile.model)
            or request.reasoning_effort not in (None, profile.reasoning_effort)
            or (request.prompt is not None and not request.prompt.strip())
            or (request.label is not None and not request.label.strip())
        ):
            raise ValueError("Child birth differs from its approved local profile")

    def _configure_child(
        self,
        parent: UUID,
        request: SpawnAgent,
        scope: BirthCallerScope,
    ) -> AgentConfig:
        state, numbers = self._state, self._numbers
        with scope():
            self._check_request(parent, request)
            if numbers is None:
                raise PeerContractError("Managed birth has no Agent number slot")
            caller_key = OperationKey(
                str(self._allocate()) if request.operation_key is None else request.operation_key
            )
            scoped_key = OperationKey(
                "sdk-birth-v1:"
                + body_digest(canonical_json({"parent": str(parent), "key": caller_key.value}))
            )
            receipt = body_digest(scoped_key.value.encode())
            intent = body_digest(
                canonical_json(
                    {
                        "parent": str(parent),
                        "profile": managed_profile_digest(state.profile),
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
                alias=reserved.alias,
                label=request.label,
                display_to_user=request.display_to_user,
            )
            result = _configure_birth(
                BirthRequest(
                    state.home,
                    state.path,
                    state.profile.workspace_root,
                    scoped_key,
                    state.profile.node_key_file,
                    state.profile.model,
                    facts,
                    request.prompt,
                ),
                state.home,
                lambda: reserved.agent,
                _write_json,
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

    async def create_child(self, parent: UUID, request: SpawnAgent, scope: BirthCallerScope) -> int:
        async def commit() -> int:
            entry = await asyncio.to_thread(self._configure_child, parent, request, scope)
            await self._register(entry)
            facts = entry.managed_birth
            if facts is None or facts.alias is None:
                raise PeerContractError("Managed child has no Agent number")
            if request.prompt is not None:
                _ = await asyncio.to_thread(
                    self._writes.accept,
                    InboundRequest(
                        entry.agent,
                        0,
                        OriginPrincipal(f"agent:{parent}"),
                        OperationKey(f"birth-prompt:{facts.receipt}"),
                        "chat",
                        request.prompt,
                    ),
                )
            return facts.alias

        async def outcome() -> int | Exception:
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


class _Arguments(argparse.Namespace):
    home: Path
    config: Path
    workspace_root: Path
    node_key_file: Path
    operation_key: str
    model: str | None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Configure a fresh owner-local Agent while the node is stopped."
    )
    _ = parser.add_argument("--home", type=Path, required=True, help="Absolute node home")
    _ = parser.add_argument(
        "--config", type=Path, required=True, help="Node JSON config in the node home"
    )
    _ = parser.add_argument(
        "--workspace-root", type=Path, required=True, help="Parent directory for a fresh workspace"
    )
    _ = parser.add_argument(
        "--node-key-file",
        type=Path,
        required=True,
        help="Private enrolled node key in the node home",
    )
    _ = parser.add_argument(
        "--operation-key", required=True, help="Stable caller key for this creation"
    )
    _ = parser.add_argument("--model", default=None, help="Optional Claude model for the new Agent")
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
    )
    _ = sys.stdout.write(receipt.model_dump_json() + "\n")


if __name__ == "__main__":
    main()
