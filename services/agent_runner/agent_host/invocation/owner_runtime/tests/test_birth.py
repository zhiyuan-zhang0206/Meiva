from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.owner_write import OperationKey
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, PeerContractError, body_digest
from base.db.sqlite.write import write_transaction
from base.host.atomic_io import write_text_atomic
from base.native_process.root_control.instance_lock import AlreadyRunningError
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.birth import (
    BirthRequest,
    configure_birth,
)
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    AgentConfig,
    NodeConfig,
    SignedDocument,
    read_config,
)
from services.agent_runner.agent_host.invocation.owner_runtime.provision import provision
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

_BIRTH_AGENT = UUID("0190a000-0000-7000-8000-000000000003")


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pass


def _fixture(path: Path) -> tuple[BirthRequest, AgentConfig]:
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


def _commit(path: Path, body: str) -> None:
    write_text_atomic(path, body, encoding="utf-8", mode=0o600, sync_parent=True)


def test_birth_reuses_reserved_identity_and_workspace_after_failed_config_write(
    tmp_path: Path,
) -> None:
    request, old_agent = _fixture(tmp_path)
    allocated: list[UUID] = []

    def allocate() -> UUID:
        allocated.append(_BIRTH_AGENT)
        return _BIRTH_AGENT

    def fail_config(path: Path, body: str) -> None:
        if path == request.config:
            raise OSError("simulate unavailable config replacement")
        _commit(path, body)

    with pytest.raises(OSError, match="unavailable config replacement"):
        _ = configure_birth(request, allocate_agent=allocate, write_json=fail_config)
    assert read_config(request.config, home=request.home).agents == [old_agent]
    prepared = set(request.workspace_root.iterdir()) - {old_agent.workspace}
    assert len(prepared) == 1
    result = configure_birth(request, allocate_agent=allocate, write_json=_commit)
    assert result.workspace in prepared
    assert result.workspace != old_agent.workspace
    assert result.route.agent == _BIRTH_AGENT
    assert result.route.chain()[0].kind is LinkKind.BIRTH
    assert allocated == [_BIRTH_AGENT]

    config = read_config(request.config, home=request.home)
    assert config.agents[0] == old_agent
    assert len(config.agents) == 2
    assert config.routes == []
    assert configure_birth(request, allocate_agent=allocate, write_json=_commit) == result
    assert allocated == [_BIRTH_AGENT]
    assert set(request.workspace_root.iterdir()) == {*prepared, old_agent.workspace}


def test_birth_starts_and_reopens_under_normal_provisioning(tmp_path: Path) -> None:
    request, old_agent = _fixture(tmp_path)
    result = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    config = read_config(request.config, home=request.home)
    agents = request.home / "state" / "agents"
    agents.mkdir()
    node = OwnerLocalNode(
        agents,
        agents.parent / "node.db",
        MembershipLog(CLUSTER, public_key(KEYS[OPERATOR]), config.genesis_digest),
        "mini",
        False,
        2,
        Lock(),
    )
    writes = OwnerLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    active = provision(writes, config).local_agents
    active_restarted = provision(
        writes, read_config(request.config, home=request.home)
    ).local_agents
    assert active == active_restarted == {old_agent.agent, _BIRTH_AGENT}
    _, place, evidence = writes.read_route_snapshot(_BIRTH_AGENT)
    assert (place.generation, place.owner_node) == (0, "mini")
    assert evidence == result.route.chain()


def test_birth_rejects_other_enrolled_key_and_replaced_workspace(tmp_path: Path) -> None:
    request, _ = _fixture(tmp_path)
    other_key = request.home / "other-binding"
    _ = other_key.write_text(KEYS["air"].private_bytes_raw().hex())
    other_key.chmod(0o600)
    with pytest.raises(PeerContractError, match="does not match the configured local member"):
        _ = configure_birth(
            replace(request, key_file=other_key),
            allocate_agent=lambda: _BIRTH_AGENT,
            write_json=_commit,
        )
    assert not (request.home / "state" / "births").exists()

    result = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    _ = result.workspace.rename(request.workspace_root / "displaced")
    result.workspace.mkdir()
    config_before = request.config.read_bytes()
    with pytest.raises(ValueError, match="workspace was replaced"):
        _ = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    assert request.config.read_bytes() == config_before


def test_birth_does_not_reuse_key_for_different_config_or_stale_membership(tmp_path: Path) -> None:
    request, _ = _fixture(tmp_path)
    _ = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    with pytest.raises(ValueError, match="operation key already identifies a different creation"):
        _ = configure_birth(
            replace(request, model="different"),
            allocate_agent=lambda: _BIRTH_AGENT,
            write_json=_commit,
        )

    genesis = signed_membership()
    trust = verify_document(genesis)
    head = signed_membership(version=2, previous=trust.revision)
    log = MembershipLog(CLUSTER, trust.operator_key, trust.revision.digest)
    with write_transaction(request.home / "state" / "node.db", darwin=False, timeout_s=2) as conn:
        log.create_schema(conn)
        log.append(conn, genesis)
        log.append(conn, head)
    with pytest.raises(PeerContractError, match="does not extend the committed head"):
        _ = configure_birth(
            replace(request, operation_key=OperationKey("stale")),
            allocate_agent=lambda: _BIRTH_AGENT,
            write_json=_commit,
        )


def test_birth_requires_daemon_instance_lock(tmp_path: Path) -> None:
    request, _ = _fixture(tmp_path)
    lock = HeldInstanceLock(request.home)
    try:
        with pytest.raises(AlreadyRunningError):
            _ = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, write_json=_commit)
    finally:
        lock.close()
