import json
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

import pytest
import zstandard

from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, body_digest
from base.db.sqlite.write import read_transaction, write_transaction
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import extend_jsonl_anchor
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    AgentConfig,
    NodeConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.owner_runtime.forward_resume_proof import (
    ForwardCompanions,
    ForwardResumeProof,
    stage_forward_resume,
)
from services.agent_runner.agent_host.invocation.owner_runtime.provision import provision

_SESSION = UUID("0198c1a0-0000-7000-8000-000000000022")
_OPERATION = UUID("0198c1a0-0000-7000-8000-000000000023")
_TIMESTAMP = "2026-12-13T00:00:00Z"
_SCOPE = "a" * 64
_HARNESSES = (Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY)
type FixtureHarness = Literal[Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY]


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pass


def _signed(payload: bytes, signature: bytes) -> SignedDocument:
    return SignedDocument(payload=payload.decode(), signature=signature.hex())


def _raw_record(provider: Path, workspace: Path, harness: FixtureHarness) -> tuple[Path, bytes]:
    session = str(_SESSION)
    if harness is Harness.CLAUDE_CODE:
        path = project_record_path(provider, workspace, session)
        row = {"type": "user", "sessionId": session, "timestamp": _TIMESTAMP}
    elif harness is Harness.CODEX:
        path = provider / "sessions/2026/12/13" / f"rollout-fixture-{session}.jsonl.zst"
        row = {"type": "session_meta", "payload": {"id": session}}
    else:
        path = (
            provider
            / ".gemini/antigravity-cli/brain"
            / session
            / ".system_generated/logs/transcript_full.jsonl"
        )
        row = {
            "type": "PLANNER_RESPONSE",
            "created_at": _TIMESTAMP,
            "status": "DONE",
            "content": "history",
            "step_index": 1,
        }
    path.parent.mkdir(parents=True)
    raw = json.dumps(row).encode() + b"\n"
    _ = path.write_bytes(
        zstandard.ZstdCompressor().compress(raw) if harness is Harness.CODEX else raw
    )
    return path, raw


def _fixture(
    path: Path, harness: FixtureHarness
) -> tuple[OwnerLocalWrites, NodeConfig, ForwardResumeProof, Path]:
    home = path / "daemon"
    agents = home / "state/agents"
    agents.mkdir(parents=True)
    workspace = path / "workspace"
    workspace.mkdir()
    provider = path / "provider"
    provider.mkdir()
    registry = FileSessionRegistry(path / "frozen-registry")
    registry.save(
        SessionRecord(
            7, str(_SESSION), str(workspace), "fixture", _TIMESTAMP, _TIMESTAMP, harness.value, 4
        )
    )
    record, raw = _raw_record(provider, workspace, harness)
    genesis, origin = signed_membership(), signed_origin("mini")
    token = home / "local-token"
    config = NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS[OPERATOR]).hex(),
        genesis_digest=body_digest(genesis.signing_bytes()),
        membership=[_signed(genesis.signing_bytes(), genesis.signature)],
        agents=[
            AgentConfig(
                agent=AGENT,
                workspace=workspace,
                activate=True,
                harness=harness,
                forward_resume_registry=registry.root,
                placement=[_signed(origin.signing_bytes(), origin.signature)],
            )
        ],
        claude=Path("/usr/bin/false"),
        claude_config_dir=provider,
        codex=Path("/usr/bin/false"),
        codex_home=provider,
        antigravity=Path("/usr/bin/false"),
        antigravity_home=provider,
        port=8478,
        local_token_file=token,
    )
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
    inactive = config.agents[0].model_copy(update={"activate": False})
    _ = provision(writes, config.model_copy(update={"agents": [inactive]}), home=home)
    proof = ForwardResumeProof(
        domain="meiva.provider-forward-resume.v1",
        cluster=CLUSTER,
        agent=AGENT,
        origin_digest=origin.digest(),
        original_owner="mini",
        source_snapshot_sha256="b" * 64,
        source_stage_scope_sha256=_SCOPE,
        source_writer_fenced=True,
        unresolved_work=0,
        drain_receipt_sha256="c" * 64,
        legacy_agent_id=7,
        legacy_epoch=3,
        legacy_placement_revision=0,
        provider_generation=4,
        harness=harness.value,
        session_id=_SESSION,
        source_registry_sha256=sha256(registry.path(7, harness.value).read_bytes()).hexdigest(),
        workspace_path_sha256=sha256(str(workspace).encode()).hexdigest(),
        operation=_OPERATION,
        record_sha256=sha256(record.read_bytes()).hexdigest(),
        forward_floor=len(raw),
        prefix_anchor=extend_jsonl_anchor("0" * 64, raw),
        historical_status="archived_unproven",
        companions=ForwardCompanions(input_ledger=None, unproven_inputs=None, timing=None)
        if harness is Harness.ANTIGRAVITY
        else None,
    )
    return writes, config, proof, record


def _stage(
    writes: OwnerLocalWrites, proof: ForwardResumeProof, *, wrong_signer: bool = False
) -> None:
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    payload = proof.signing_bytes()
    signature = KEYS["air" if wrong_signer else OPERATOR].sign(payload)
    with write_transaction(database, darwin=False, timeout_s=2) as conn:
        _ = conn.execute("CREATE TABLE legacy_offline_scope (scope TEXT PRIMARY KEY) STRICT")
        _ = conn.execute("INSERT INTO legacy_offline_scope VALUES (?)", (_SCOPE,))
        stage_forward_resume(conn, payload, signature)
        stage_forward_resume(conn, payload, signature)


def _status(writes: OwnerLocalWrites) -> AuthorityStatus | None:
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with read_transaction(database, timeout_s=2) as conn:
        return AgentAuthorityStore(CLUSTER, AGENT, "mini").read(conn).status


@pytest.mark.parametrize("harness", _HARNESSES)
def test_forward_boundary_selects_old_session_from_reopened_database(
    tmp_path: Path, harness: FixtureHarness
) -> None:
    writes, config, proof, _ = _fixture(tmp_path.resolve(), harness)
    home = config.local_token_file.parent
    _stage(writes, proof)
    assert _status(writes) is AuthorityStatus.RELINQUISHED
    for _ in range(2):
        reopened = provision(writes, config, home=home)
        assert reopened.local_agents == {AGENT}
        assert reopened.initial_sessions == {AGENT: str(_SESSION)}
    assert _status(writes) is AuthorityStatus.ACTIVE


@pytest.mark.parametrize(
    "failure",
    ["off", "missing", "other_key", "generation", "origin", "scope", "record", "companion"],
)
def test_forward_boundary_fails_closed_at_normal_startup(tmp_path: Path, failure: str) -> None:
    writes, config, proof, record = _fixture(tmp_path.resolve(), Harness.ANTIGRAVITY)
    home = config.local_token_file.parent
    if failure != "missing":
        change = {
            "generation": {"provider_generation": 3},
            "origin": {"original_owner": "air"},
            "scope": {"source_stage_scope_sha256": "e" * 64},
        }.get(failure, {})
        _stage(writes, proof.model_copy(update=change), wrong_signer=failure == "other_key")
    if failure == "off":
        entry = config.agents[0].model_copy(update={"forward_resume_registry": None})
        config = config.model_copy(update={"agents": [entry]})
    if failure == "record":
        _ = record.write_bytes(record.read_bytes() + b'{"type":"extra"}\n')
    if failure == "companion":
        _ = record.with_name("meiva-inputs.unproven.json").write_bytes(b"[]")
    assert not provision(writes, config, home=home).local_agents
    assert _status(writes) is AuthorityStatus.RELINQUISHED
