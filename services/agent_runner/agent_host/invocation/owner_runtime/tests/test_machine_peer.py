from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.sqlite_store import read_inbound_facts
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import PeerContractError, body_digest
from base.daemon.schedules.occurrence import OccurrenceKey, OccurrenceRecord, OccurrenceState
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    ScheduleWake,
    import_owner_schedule,
    install_owner_schedule_schema,
)
from base.daemon.schedules.sqlite_store import (
    MachineScheduleScope,
    insert_occurrence,
    install_occurrence_schema,
)
from base.db.sqlite.write import read_transaction, write_transaction
from services.agent_runner.agent_host.invocation.agent_message_wire import (
    AgentMessagePacket,
    AgentMessageScope,
    signed_message_packet,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites

from ..peer.machine_peer import MachineSchedulePeer, MachineScheduleReceiptUnavailableError
from ..peer.machine_peer_wire import (
    MACHINE_ACK,
    MACHINE_LOOKUP,
    MACHINE_SUBMIT,
    MachineScheduleGrant,
    MachineScheduleSend,
    verify_machine_schedule_grant,
)

_NOMINAL = datetime(2026, 1, 1, tzinfo=UTC)
_SLOT = OccurrenceKey("17", _NOMINAL)
_BIRTH = "f" * 64


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _owner(home: Path, machine: str) -> OwnerLocalWrites:
    directory = home / "agents"
    directory.mkdir(parents=True)
    genesis = signed_membership()
    trust = verify_document(genesis)
    writes = OwnerLocalWrites(
        OwnerLocalNode(
            directory,
            home / "node.db",
            MembershipLog(CLUSTER, trust.operator_key, trust.revision.digest),
            machine,
            False,
            2,
            Lock(),
        ),
        lambda principal, agent: principal.value == "machine-schedule:mini" and agent == AGENT,
        _NoWake(),
    )
    writes.append_membership(genesis)
    return writes


def _peers(tmp_path: Path) -> tuple[MachineSchedulePeer, MachineSchedulePeer, MachineScheduleGrant]:
    source = _owner(tmp_path / "source", "mini")
    target = _owner(tmp_path / "target", "air")
    (target.node.agent_state_dir / str(AGENT)).mkdir()
    target.activate(AGENT, (signed_origin("air"),))
    definition = OwnerScheduleDefinition(
        schedule_id=17,
        trigger_kind="at",
        script="pass",
        timeout_seconds=9,
        next_launch_at=_NOMINAL,
        enabled=True,
        run_at=_NOMINAL,
        cron_expr=None,
        interval_seconds=None,
        timezone="UTC",
        secret_env_vars=(),
    )
    with write_transaction(source.node.node_database, darwin=False, timeout_s=2) as conn:
        MachineScheduleScope(CLUSTER, "mini").bind(conn)
        install_owner_schedule_schema(conn)
        install_occurrence_schema(conn)
        import_owner_schedule(conn, definition)
        insert_occurrence(conn, OccurrenceRecord(_SLOT, OccurrenceState.CLAIMED, 0))
    approval = MachineScheduleGrant(
        cluster=CLUSTER,
        source="mini",
        schedule=17,
        script_digest=definition.script_digest,
        target=AGENT,
        audience="air",
        generation=0,
    ).wire()
    grant = verify_machine_schedule_grant(
        verify_document(signed_membership()), approval, KEYS["operator"].sign(approval)
    )
    grants = {body_digest(approval): grant}
    return (
        MachineSchedulePeer(source, KEYS["mini"].sign, grants),
        (MachineSchedulePeer(target, KEYS["air"].sign, grants)),
        grant,
    )


@pytest.mark.asyncio
async def test_lost_ack_cold_machine_sender_only_queries_committed_receipt(tmp_path: Path) -> None:
    source, target, grant = _peers(tmp_path)
    actions: list[str] = []

    async def lose_ack(packet: AgentMessagePacket) -> AgentMessagePacket:
        actions.append(packet.envelope.action)
        if packet.envelope.action == MACHINE_SUBMIT:
            _ = target.receive(packet)
        raise ConnectionError("fixture link down")

    async def reconnect(packet: AgentMessagePacket) -> AgentMessagePacket:
        actions.append(packet.envelope.action)
        return target.receive(packet)

    with pytest.raises(MachineScheduleReceiptUnavailableError):
        await source.send(grant, _SLOT, _BIRTH, 1, "only effect", lose_ack)
    assert source.has_pending(_SLOT)
    restarted = MachineSchedulePeer(source.writes, source.sign, source.grants)
    await restarted.reconcile_pending(reconnect)
    await restarted.send(grant, _SLOT, _BIRTH, 1, "only effect", reconnect)
    assert not restarted.has_pending(_SLOT)

    async def offline(_packet: AgentMessagePacket) -> AgentMessagePacket:
        raise ConnectionError("fixture did not reach the peer")

    with pytest.raises(MachineScheduleReceiptUnavailableError):
        await restarted.send(grant, _SLOT, _BIRTH, 2, "unconfirmed effect", offline)
    with pytest.raises(MachineScheduleReceiptUnavailableError):
        await restarted.send(grant, _SLOT, _BIRTH, 2, "unconfirmed effect", reconnect)
    assert restarted.has_pending(_SLOT)
    assert actions == [MACHINE_SUBMIT, MACHINE_LOOKUP, MACHINE_LOOKUP, MACHINE_LOOKUP]
    target_db = target.writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with read_transaction(target_db, timeout_s=2) as conn:
        (fact,) = read_inbound_facts(conn, AGENT, after_id=0, limit=3)
    assert fact.content == "only effect"
    assert fact.receipt.principal.value == "machine-schedule:mini"


@pytest.mark.asyncio
async def test_machine_sender_rejects_ack_signed_by_another_enrolled_node(tmp_path: Path) -> None:
    source, target, grant = _peers(tmp_path)

    async def forged_ack(packet: AgentMessagePacket) -> AgentMessagePacket:
        reply = target.receive(packet)
        return signed_message_packet(
            KEYS["laptop-air"].sign,
            AgentMessageScope(CLUSTER, "laptop-air", "mini", AGENT, 0),
            action=MACHINE_ACK,
            body=reply.body,
        )

    with pytest.raises(PeerContractError, match="another target placement"):
        await source.send(grant, _SLOT, _BIRTH, 1, "only effect", forged_ack)
    assert source.has_pending(_SLOT)


@pytest.mark.parametrize("sender,generation", [("laptop-air", 0), ("mini", 1)])
def test_machine_receiver_requires_exact_source_and_current_target(
    tmp_path: Path, sender: str, generation: int
) -> None:
    _, target, original = _peers(tmp_path)
    proof = original.model_copy(update={"generation": generation}).wire()
    grant = verify_machine_schedule_grant(
        verify_document(signed_membership()), proof, KEYS["operator"].sign(proof)
    )
    receiver = MachineSchedulePeer(target.writes, target.sign, {body_digest(proof): grant})
    request = MachineScheduleSend(
        grant=body_digest(proof),
        nominal_fire_at=_SLOT.nominal_fire_at_iso,
        caller_birth=_BIRTH,
        ordinal=1,
        wake=ScheduleWake(agent=AGENT, content="refused effect"),
    )
    packet = signed_message_packet(
        KEYS[sender].sign,
        AgentMessageScope(CLUSTER, sender, "air", AGENT, generation),
        action=MACHINE_SUBMIT,
        body=request.wire(),
    )
    with pytest.raises(PeerContractError):
        _ = receiver.receive(packet)
    target_db = target.writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with read_transaction(target_db, timeout_s=2) as conn:
        assert not read_inbound_facts(conn, AGENT, after_id=0, limit=3)
