import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from shutil import copyfile, copytree
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.owner_write import AgentFrozenError, DeliveryResult, NotCurrentOwnerError
from base.agents.runtime_events.owner_provider_writer import (
    acquire_provider_writer,
    release_provider_writer,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    signed_link,
    signed_membership,
    signed_origin,
    signed_request,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    OPERATOR,
    InvalidSignatureError,
    PeerContractError,
)
from base.daemon.schedules.occurrence import (
    ClaimRejectionReason,
    OccurrenceKey,
    OccurrenceTransition,
)
from base.db.sqlite.write import read_transaction
from services.agent_runner.agent_host.invocation.handoff import (
    HandoffAck,
    HandoffError,
    HandoffOffer,
    HandoffTrees,
    OwnerHandoff,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites

_MODULE = "services.agent_runner.agent_host.invocation.handoff"
_OPERATION = "handoff-001"


class _QuietWake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


@dataclass(frozen=True, slots=True)
class _TestNode:
    home: Path
    node: str
    log: MembershipLog

    @property
    def agent_db(self) -> Path:
        return self.home / "state" / "agents" / str(AGENT) / "agent.db"

    def host(self) -> OwnerLocalWrites:
        agents = self.home / "state" / "agents"
        return OwnerLocalWrites(
            OwnerLocalNode(
                agents,
                self.home / "state" / "node.db",
                self.log,
                self.node,
                darwin=False,
                timeout_s=3.0,
                commit_gate=Lock(),
            ),
            admit_inbound=lambda principal, agent: (
                principal.value == f"agent:{OTHER_AGENT}" and agent == AGENT
            ),
            waker=_QuietWake(),
        )

    def initialize(self) -> OwnerLocalWrites:
        keyfile = self.home / "key"
        self.agent_db.parent.mkdir(parents=True)
        self.agent_db.parent.with_name(str(OTHER_AGENT)).mkdir()
        _ = keyfile.write_text(KEYS[self.node].private_bytes_raw().hex(), encoding="ascii")
        keyfile.chmod(0o600)
        host = self.host()
        host.append_membership(signed_membership())
        sender = signed_link(
            index=0,
            owner="mba",
            kind=LinkKind.ORIGIN,
            previous=None,
            signer=OPERATOR,
            agent=OTHER_AGENT,
        )
        host.observe(OTHER_AGENT, (sender,))
        return host

    def cli(self, *phase: str) -> bytes:
        result = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                _MODULE,
                "--home",
                str(self.home),
                "--cluster",
                CLUSTER,
                "--node",
                self.node,
                "--operator-key",
                self.log.operator_key.hex(),
                "--genesis",
                self.log.genesis_digest,
                "--signing-key-file",
                str(self.home / "key"),
                *phase,
            ],
            capture_output=True,
            check=False,
            timeout=25,
        )
        assert result.returncode == 0, result.stderr.decode()
        return result.stdout


def _deliver(
    host: OwnerLocalWrites, *, generation: int, key: str = "delivery-001"
) -> DeliveryResult:
    body = json.dumps(
        {
            "agent": str(AGENT),
            "routed_generation": generation,
            "operation_key": key,
            "kind": "chat",
            "content": "committed inbox fact",
        }
    ).encode()
    envelope = signed_request(agent=OTHER_AGENT, audience=host.node.local_node, body=body)
    return host.accept_peer(AGENT, envelope, body)


def _trees(path: Path) -> HandoffTrees:
    return HandoffTrees(path / "workspace", path / "provider")


def _tree_args(trees: HandoffTrees) -> tuple[str, ...]:
    return "--workspace", str(trees.workspace), "--provider", str(trees.provider)


def test_handoff_export_requires_retired_provider_writer(tmp_path: Path) -> None:
    trust = verify_document(signed_membership())
    source = _TestNode(
        tmp_path.resolve(),
        "mini",
        MembershipLog(CLUSTER, trust.operator_key, trust.revision.digest),
    )
    host = source.initialize()
    host.activate(AGENT, (signed_origin(),))
    trees = _trees(source.home)
    trees.workspace.mkdir()
    trees.provider.mkdir()
    owner = OwnerHandoff(host, KEYS[source.node].sign)
    with host.local_turn_transaction(AGENT, write=True) as (conn, state):
        acquire_provider_writer(conn, writer=OTHER_AGENT, generation=state.placement.generation)
    owner.freeze(AGENT, _OPERATION, "air")
    with pytest.raises(HandoffError, match="unretired provider writer"):
        _ = owner.export(AGENT, _OPERATION, drained=lambda _agent: True, trees=trees)
    with host.local_turn_transaction(AGENT, write=True) as (conn, state):
        release_provider_writer(conn, writer=OTHER_AGENT, generation=state.placement.generation)
    _offer, snapshot = owner.export(AGENT, _OPERATION, drained=lambda _agent: True, trees=trees)
    assert snapshot.is_file()


def test_offline_handoff_transfers_live_wal_and_recovers_lost_outputs(tmp_path: Path) -> None:
    trust = verify_document(signed_membership())
    log = MembershipLog(CLUSTER, trust.operator_key, trust.revision.digest)
    source, target, third = (
        _TestNode(tmp_path.resolve() / name, name, log) for name in ("mini", "air", "mba")
    )
    old, new, peer = source.initialize(), target.initialize(), third.initialize()
    origin = signed_origin()
    old.activate(AGENT, (origin,))
    new.observe(AGENT, (origin,))
    peer.observe(AGENT, (origin,))
    trees = _trees(source.home)
    trees.workspace.mkdir()
    _ = (trees.workspace / "note").write_text("workspace fact")
    trees.provider.mkdir()
    _ = (trees.provider / "session.jsonl").write_text('{"session":"fixture"}\n')

    done = OccurrenceKey("plan", datetime(2026, 12, 12, tzinfo=UTC))
    uncertain = OccurrenceKey("plan", datetime(2026, 12, 13, tzinfo=UTC))
    with read_transaction(source.agent_db, timeout_s=3) as pinned:
        assert pinned.execute("SELECT count(*) FROM owner_inbox").fetchone() == (0,)
        original = _deliver(old, generation=0).receipt
        _record_schedule_outcomes(old, done, uncertain)
        assert source.agent_db.with_name("agent.db-wal").stat().st_size > 0
        _transfer(source, target, trees)
        assert pinned.execute("SELECT count(*) FROM owner_inbox").fetchone() == (0,)

    with pytest.raises(NotCurrentOwnerError):
        _ = _deliver(source.host(), generation=0)
    active = target.host()
    _, placement, chain = active.read_route_snapshot(AGENT)
    assert placement.owner_node == "air" and placement.generation == 1
    third.host().observe(AGENT, chain)
    assert third.host().read_route_snapshot(AGENT)[1] == placement
    replay = _deliver(active, generation=1)
    assert replay.receipt == original and not replay.inserted
    assert _deliver(active, generation=1, key="new-delivery").inserted
    assert (
        active.claim_occurrence(AGENT, done).decision.reason
        is ClaimRejectionReason.ALREADY_COMPLETED
    )
    assert not active.claim_occurrence(AGENT, uncertain).inserted
    with pytest.raises(PeerContractError, match="stale placement"):
        source.host().activate(AGENT, (origin,))
    _return_to_source(source, target, trees)


def _record_schedule_outcomes(
    old: OwnerLocalWrites,
    done: OccurrenceKey,
    uncertain: OccurrenceKey,
) -> None:
    assert old.claim_occurrence(AGENT, done).inserted
    assert old.transition_occurrence(
        AGENT, done, OccurrenceTransition.MARK_COMPLETED, expected_generation=0
    ).transitioned
    assert old.claim_occurrence(AGENT, uncertain).inserted
    assert old.transition_occurrence(
        AGENT, uncertain, OccurrenceTransition.MARK_EXECUTION_UNKNOWN, expected_generation=0
    ).transitioned


def _return_to_source(source: _TestNode, target: _TestNode, trees: HandoffTrees) -> None:
    owner = OwnerHandoff(target.host(), KEYS[target.node].sign)
    former_owner = OwnerHandoff(source.host(), KEYS[source.node].sign)
    target_trees = _trees(target.home)
    owner.freeze(AGENT, "return-002", source.node)
    offer, snapshot = owner.export(
        AGENT, "return-002", drained=lambda _agent: True, trees=target_trees
    )
    ack = former_owner.stage(offer, snapshot, trees=trees)
    assert former_owner.stage(offer, snapshot, trees=trees) == ack
    grant = owner.grant(offer, ack)
    assert owner.grant(offer, ack) == grant
    chain = former_owner.activate(offer, grant, trees=trees)
    assert former_owner.activate(offer, grant, trees=trees) == chain
    assert chain[-1].generation == 2 and chain[-1].owner_node == source.node
    assert not _deliver(source.host(), generation=2, key="new-delivery").inserted
    with pytest.raises(NotCurrentOwnerError):
        _ = _deliver(target.host(), generation=1)
    historical = HandoffOffer.model_validate_json((target.home / "offer.json").read_bytes())
    historical_ack = HandoffAck.model_validate_json((source.home / "ack.json").read_bytes())
    assert former_owner.grant(historical, historical_ack) == chain[1]


def _transfer(source: _TestNode, target: _TestNode, trees: HandoffTrees) -> None:
    _ = source.cli("freeze", str(AGENT), _OPERATION, target.node)
    _ = source.cli("freeze", str(AGENT), _OPERATION, target.node)
    with pytest.raises(AgentFrozenError):
        _ = _deliver(source.host(), generation=0)
    with pytest.raises(PeerContractError, match="frozen generation"):
        source.host().activate(AGENT, (signed_origin(),))
    source_handoff = OwnerHandoff(source.host(), KEYS[source.node].sign)
    with pytest.raises(HandoffError, match="still has running work"):
        _ = source_handoff.export(AGENT, _OPERATION, drained=lambda _agent: False, trees=trees)
    with pytest.raises(HandoffError, match="already bound"):
        source_handoff.freeze(AGENT, _OPERATION, "mba")
    offer_file = target.home / "offer.json"
    export_args = ("export", str(AGENT), _OPERATION, "--drained", *_tree_args(trees))
    offered = source.cli(*export_args)
    assert source.cli(*export_args) == offered
    _ = offer_file.write_bytes(offered)
    offer = HandoffOffer.model_validate_json(offered)
    incoming = target.home / "incoming.db"
    _ = copyfile(source.agent_db.with_name("handoff-0.db"), incoming)
    target_trees = _trees(target.home)
    _ = copytree(trees.workspace, target_trees.workspace)
    _ = copytree(trees.provider, target_trees.provider)
    target_handoff = OwnerHandoff(target.host(), KEYS[target.node].sign)
    broken_db = target.home / "broken.db"
    _ = broken_db.write_bytes(b"unverified bytes")
    with pytest.raises(HandoffError, match="database bytes differ"):
        _ = target_handoff.stage(offer, broken_db, trees=target_trees)

    stage_args = ("stage", str(offer_file), str(incoming), *_tree_args(target_trees))
    staged = target.cli(*stage_args)
    incoming.unlink()
    assert target.cli(*stage_args) == staged
    with pytest.raises(NotCurrentOwnerError):
        _ = _deliver(target.host(), generation=1)
    ack_file = source.home / "ack.json"
    _ = ack_file.write_bytes(staged)
    with pytest.raises(InvalidSignatureError):
        _ = source_handoff.grant(offer, HandoffAck(offer=offer.digest(), signature="00" * 64))
    grant_args = ("grant", str(offer_file), str(ack_file))
    granted = source.cli(*grant_args)
    assert source.cli(*grant_args) == granted
    with pytest.raises(NotCurrentOwnerError):
        _ = _deliver(source.host(), generation=0)
    grant_file = target.home / "grant.json"
    _ = grant_file.write_bytes(granted)
    activate = ("activate", str(offer_file), str(grant_file), *_tree_args(target_trees))
    envelope = HandoffAck.model_validate_json(staged)
    grant = source_handoff.grant(offer, envelope)
    _assert_target_rechecks_trees(target, target_handoff, offer, grant, target_trees)
    _ = target.cli(*activate)
    _ = target.cli(*activate)


def _assert_target_rechecks_trees(
    target: _TestNode,
    handoff: OwnerHandoff,
    offer: HandoffOffer,
    grant: PlacementLink,
    target_trees: HandoffTrees,
) -> None:
    provider_record = target_trees.provider / "session.jsonl"
    original_record = provider_record.read_bytes()
    _ = provider_record.write_bytes(b"changed during staging")
    with pytest.raises(HandoffError, match="provider tree differs"):
        _ = handoff.activate(offer, grant, trees=target_trees)
    with pytest.raises(NotCurrentOwnerError):
        _ = _deliver(target.host(), generation=1)
    _ = provider_record.write_bytes(original_record)


def test_workspace_git_links_and_provider_symlinks_are_refused(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    trees = _trees(root)
    state = root / "state"
    trees.workspace.mkdir()
    trees.provider.mkdir()
    state.mkdir()
    git_link = trees.workspace / ".git"
    registration = b"gitdir: /elsewhere/project.git/worktrees/workspace\n"
    _ = git_link.write_bytes(registration)
    with pytest.raises(HandoffError, match="self-contained Git workspace"):
        _ = trees.fingerprints(agent_state_dir=state, durable=False, darwin=False)
    assert git_link.read_bytes() == registration
    git_link.unlink()

    attachment = root / "attachment"
    _ = attachment.write_bytes(b"external provider attachment")
    link = trees.provider / "attachment"
    link.symlink_to(attachment)
    with pytest.raises(HandoffError, match="does not follow symbolic links"):
        _ = trees.fingerprints(agent_state_dir=state, durable=False, darwin=False)
    assert link.readlink() == attachment
    assert attachment.read_bytes() == b"external provider attachment"
