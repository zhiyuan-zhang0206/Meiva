import argparse
import os
import sys
from pathlib import Path
from threading import Lock
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ConfigDict

from base.agents.incarnation.identity import parse_agent_uuid
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import PlacementLink
from base.cluster.authority.peer_contract.wire import decode_placement_link
from base.host.private_storage import open_private_file
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

from ..owner_local import OwnerLocalNode, OwnerLocalWrites
from . import HandoffAck, HandoffOffer, HandoffTrees, OwnerHandoff


class _Options(argparse.Namespace):
    home: Path
    cluster: str
    node: str
    operator_key: str
    genesis: str
    signing_key_file: Path
    phase: str
    agent: UUID
    operation_key: str
    target: str
    drained: bool
    workspace: Path
    provider: Path
    offer: Path
    database: Path
    ack: Path
    grant: Path


class _GrantFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    payload: str
    signature: str

    def decode(self) -> PlacementLink:
        return decode_placement_link(bytes.fromhex(self.payload), bytes.fromhex(self.signature))


class _QuietWake:
    def wake(self, agent: UUID) -> None:
        pass


def _parse_options(argv: list[str]) -> _Options:
    parser = argparse.ArgumentParser(
        description="Run an owner-local handoff phase under the agent-host instance lock."
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--cluster", required=True)
    _ = parser.add_argument("--node", required=True)
    _ = parser.add_argument("--operator-key", required=True, help="pinned Ed25519 public key, hex")
    _ = parser.add_argument(
        "--genesis", required=True, help="pinned signed membership genesis digest"
    )
    _ = parser.add_argument(
        "--signing-key-file", type=Path, required=True, help="32-byte raw node key"
    )
    phase = parser.add_subparsers(dest="phase", required=True)
    freeze = phase.add_parser("freeze")
    _ = freeze.add_argument("agent", type=parse_agent_uuid)
    _ = freeze.add_argument("operation_key")
    _ = freeze.add_argument("target")
    export = phase.add_parser("export")
    _ = export.add_argument("agent", type=parse_agent_uuid)
    _ = export.add_argument("operation_key")
    _ = export.add_argument("--drained", action="store_true", required=True)
    stage = phase.add_parser("stage")
    _ = stage.add_argument("offer", type=Path)
    _ = stage.add_argument("database", type=Path)
    grant = phase.add_parser("grant")
    _ = grant.add_argument("offer", type=Path)
    _ = grant.add_argument("ack", type=Path)
    activate = phase.add_parser("activate")
    _ = activate.add_argument("offer", type=Path)
    _ = activate.add_argument("grant", type=Path)
    for command in (export, stage, activate):
        _ = command.add_argument("--workspace", type=Path, required=True)
        _ = command.add_argument("--provider", type=Path, required=True)
    return parser.parse_args(argv, namespace=_Options())


def _run_phase(handoff: OwnerHandoff, options: _Options) -> str | None:
    match options.phase:
        case "freeze":
            handoff.freeze(options.agent, options.operation_key, options.target)
            return None
        case "export":
            offer, _ = handoff.export(
                options.agent,
                options.operation_key,
                drained=lambda _agent: options.drained,
                trees=HandoffTrees(options.workspace, options.provider),
            )
            return offer.model_dump_json()
        case "stage":
            offer = HandoffOffer.model_validate_json(options.offer.read_bytes())
            return handoff.stage(
                offer, options.database, trees=HandoffTrees(options.workspace, options.provider)
            ).model_dump_json()
        case "grant":
            offer = HandoffOffer.model_validate_json(options.offer.read_bytes())
            ack = HandoffAck.model_validate_json(options.ack.read_bytes())
            link = handoff.grant(offer, ack)
            return _GrantFile(
                payload=link.signing_bytes().hex(), signature=link.signature.hex()
            ).model_dump_json()
        case "activate":
            offer = HandoffOffer.model_validate_json(options.offer.read_bytes())
            grant = _GrantFile.model_validate_json(options.grant.read_bytes()).decode()
            _ = handoff.activate(
                offer, grant, trees=HandoffTrees(options.workspace, options.provider)
            )
            return None
        case _:
            raise ValueError(f"unexpected handoff phase {options.phase!r}")


def main(argv: list[str], *, darwin: bool) -> None:
    options = _parse_options(argv)
    instance = HeldInstanceLock(options.home)
    try:
        state = instance.claim_owner_home() / "state"
        agents = state / "agents"
        node_db = state / "node.db"
        if any(path.resolve() != path for path in (state, agents, node_db)):
            raise ValueError("handoff state must belong to the locked daemon home")
        with os.fdopen(open_private_file(str(options.signing_key_file), os.O_RDONLY), "rb") as key:
            signer = Ed25519PrivateKey.from_private_bytes(key.read(33))
        node = OwnerLocalNode(
            agents,
            node_db,
            MembershipLog(options.cluster, bytes.fromhex(options.operator_key), options.genesis),
            options.node,
            darwin=darwin,
            timeout_s=3.0,
            commit_gate=Lock(),
        )
        handoff = OwnerHandoff(
            OwnerLocalWrites(node, lambda _principal, _agent: False, _QuietWake()), signer.sign
        )
        output = _run_phase(handoff, options)
        if output is not None:
            _ = sys.stdout.write(output + "\n")
    finally:
        instance.close()


if __name__ == "__main__":
    main(sys.argv[1:], darwin=sys.platform == "darwin")
