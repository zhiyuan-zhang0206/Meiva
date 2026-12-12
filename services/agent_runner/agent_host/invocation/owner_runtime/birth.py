# meiva:link services/agent_runner/agent_host/lifecycle/docs/owner-local.md

import argparse
import secrets
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import Field

from base.agents.inbox.owner_write import OperationKey
from base.agents.incarnation.identity import build_agent_uuid, parse_agent_uuid
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import (
    LinkKind,
    PlacementLink,
)
from base.cluster.authority.peer_contract.trust import PeerContractError, body_digest
from base.cluster.authority.peer_contract.wire import (
    decode_membership_document,
    decode_placement_link,
)
from base.db.sqlite.write import read_transaction
from base.host.atomic_io import fsync_parent, write_text_atomic
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

from .config import (
    AgentConfig,
    NodeConfig,
    RouteConfig,
    SignedDocument,
    StrictJSON,
    read_config,
    read_node_key,
    require_directory,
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
    )
    signer = _enrolled_signer(config, request.key_file, home=home)
    journal = _journal_path(home, request.operation_key)
    intent = _reserve_identity(journal, creation, allocate_agent, write_json)
    reservation = _reserve_workspace(journal, intent, signer, write_json)
    agent = _new_agent(reservation)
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
            raise ValueError("birth operation key already identifies a different creation")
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
    path = _fresh_workspace(root, reservation.agent)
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


def _new_agent(reservation: BirthReservation) -> AgentConfig:
    space, document = reservation.workspace, reservation.placement
    if space is None or document is None:
        raise ValueError("birth has no committed workspace and placement reservation")
    persisted = decode_placement_link(*document.evidence())
    if persisted.signing_bytes() != _unsigned_placement(reservation).signing_bytes():
        raise PeerContractError("reserved Agent placement does not match its birth intent")
    return AgentConfig(
        agent=reservation.agent,
        workspace=space.path,
        activate=True,
        model=reservation.intent.model,
        placement=[document],
    )


def _fresh_agent(clock: Clock) -> UUID:
    return build_agent_uuid(
        timestamp_ms=int(clock.now().timestamp() * 1_000), random_bytes=secrets.token_bytes(10)
    )


def _fresh_workspace(root: Path, agent: UUID) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"{agent}-", dir=root))


def _write_json(path: Path, body: str) -> None:
    write_text_atomic(path, body, encoding="utf-8", mode=0o600, sync_parent=True)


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
        allocate_agent=lambda: _fresh_agent(clock),
        write_json=_write_json,
    )
    _ = sys.stdout.write(receipt.model_dump_json() + "\n")


if __name__ == "__main__":
    main()
