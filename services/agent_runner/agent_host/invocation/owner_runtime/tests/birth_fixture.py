from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.owner_write import OperationKey
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, body_digest
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.birth import BirthRequest
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    AgentConfig,
    NodeConfig,
    SignedDocument,
)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pass


def birth_fixture(path: Path) -> tuple[BirthRequest, AgentConfig]:
    home = path / "node"
    home.mkdir()
    key_file = home / "node-key"
    _ = key_file.write_text(KEYS["mini"].private_bytes_raw().hex())
    key_file.chmod(0o600)
    root = home / "workspaces"
    root.mkdir()
    workspace = root / "prior"
    workspace.mkdir()
    provider = home / "provider"
    provider.mkdir()
    genesis = signed_membership()
    placement = signed_origin("mini")
    old_agent = AgentConfig(
        agent=AGENT,
        workspace=workspace,
        activate=True,
        placement=[
            SignedDocument(
                payload=placement.signing_bytes().decode(),
                signature=placement.signature.hex(),
            )
        ],
    )
    config = NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS[OPERATOR]).hex(),
        genesis_digest=body_digest(genesis.signing_bytes()),
        membership=[
            SignedDocument(
                payload=genesis.signing_bytes().decode(), signature=genesis.signature.hex()
            )
        ],
        agents=[old_agent],
        claude=Path("/usr/bin/false"),
        claude_config_dir=provider,
        port=45678,
        local_token_file=home / "local-token",
    )
    config_path = home / "node.json"
    _ = config_path.write_text(config.model_dump_json(exclude_unset=True))
    return BirthRequest(
        home, config_path, root, OperationKey("create-next"), key_file, None
    ), old_agent


def birth_writer(request: BirthRequest, config: NodeConfig) -> OwnerLocalWrites:
    agents = request.home / "state" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    node = OwnerLocalNode(
        agents,
        agents.parent / "node.db",
        MembershipLog(CLUSTER, public_key(KEYS[OPERATOR]), config.genesis_digest),
        "mini",
        False,
        2,
        Lock(),
    )
    return OwnerLocalWrites(node, lambda _principal, _agent: True, _NoWake())
