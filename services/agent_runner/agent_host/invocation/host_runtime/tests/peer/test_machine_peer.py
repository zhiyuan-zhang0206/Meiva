from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import NotCurrentHostError, PrincipalNotAuthorizedError
from base.agents.inbox.sqlite_store import read_inbound_facts
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.daemon.schedules.host_definition import (
    HostScheduleDefinition,
    ScheduleWake,
    import_host_schedule,
    install_host_schedule_schema,
)
from base.daemon.schedules.occurrence import OccurrenceKey, OccurrenceRecord, OccurrenceState
from base.daemon.schedules.sqlite_store import (
    MachineScheduleScope,
    insert_occurrence,
    install_occurrence_schema,
)
from base.db.sqlite.write import read_transaction, write_transaction
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
)
from services.agent_runner.agent_host.invocation.agent_message_wire import AgentMessagePacket
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites

from ...peer.machine_peer import (
    MACHINE_LOOKUP,
    MACHINE_SUBMIT,
    MachineSchedulePeer,
    MachineScheduleReceiptUnavailableError,
    MachineScheduleSend,
)

_NOMINAL = datetime(2026, 1, 1, tzinfo=UTC)
_SLOT = OccurrenceKey("17", _NOMINAL)
_BIRTH = "f" * 64


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


class _Directory:
    async def locate(self, agent: UUID) -> AgentHome | None:
        return AgentHome("air", 0) if agent == AGENT else None

    def forget(self, agent: UUID) -> None:
        del agent


def _owner(home: Path, machine: str) -> HostLocalWrites:
    directory = home / "agents"
    directory.mkdir(parents=True)
    genesis = signed_membership()
    trust = verify_document(genesis)
    writes = HostLocalWrites(
        HostLocalNode(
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


def _peers(tmp_path: Path) -> tuple[MachineSchedulePeer, MachineSchedulePeer]:
    source = _owner(tmp_path / "source", "mini")
    target = _owner(tmp_path / "target", "air")
    (target.node.agent_state_dir / str(AGENT)).mkdir()
    target.activate(AGENT, (signed_origin("air"),))
    definition = HostScheduleDefinition(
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
        install_host_schedule_schema(conn)
        install_occurrence_schema(conn)
        import_host_schedule(conn, definition)
        insert_occurrence(conn, OccurrenceRecord(_SLOT, OccurrenceState.CLAIMED, 0))
    return (
        MachineSchedulePeer(source, AgentMessageDelivery(source, locator=_Directory())),
        MachineSchedulePeer(target, AgentMessageDelivery(target)),
    )


@pytest.mark.asyncio
async def test_lost_ack_cold_machine_sender_only_queries_committed_receipt(tmp_path: Path) -> None:
    source, target = _peers(tmp_path)
    actions: list[str] = []

    async def lose_ack(packet: AgentMessagePacket) -> AgentMessagePacket:
        actions.append(packet.action)
        if packet.action == MACHINE_SUBMIT:
            _ = target.receive(packet)
        raise ConnectionError("fixture link down")

    async def reconnect(packet: AgentMessagePacket) -> AgentMessagePacket:
        actions.append(packet.action)
        return target.receive(packet)

    with pytest.raises(MachineScheduleReceiptUnavailableError):
        await source.send(_SLOT, AGENT, _BIRTH, 1, "only effect", lose_ack)
    assert source.has_pending(_SLOT)
    restarted = MachineSchedulePeer(source.writes, source.delivery)
    await restarted.reconcile_pending(reconnect)
    await restarted.send(_SLOT, AGENT, _BIRTH, 1, "only effect", reconnect)
    assert not restarted.has_pending(_SLOT)

    async def offline(_packet: AgentMessagePacket) -> AgentMessagePacket:
        raise ConnectionError("fixture did not reach the peer")

    with pytest.raises(MachineScheduleReceiptUnavailableError):
        await restarted.send(_SLOT, AGENT, _BIRTH, 2, "unconfirmed effect", offline)
    with pytest.raises(MachineScheduleReceiptUnavailableError):
        await restarted.send(_SLOT, AGENT, _BIRTH, 2, "unconfirmed effect", reconnect)
    assert restarted.has_pending(_SLOT)
    assert actions == [MACHINE_SUBMIT, MACHINE_LOOKUP, MACHINE_LOOKUP, MACHINE_LOOKUP]
    target_db = target.writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with read_transaction(target_db, timeout_s=2) as conn:
        (fact,) = read_inbound_facts(conn, AGENT, after_id=0, limit=3)
    assert fact.content == "only effect"
    assert fact.receipt.principal.value == "machine-schedule:mini"


@pytest.mark.asyncio
async def test_machine_sender_rejects_an_ack_from_another_node(tmp_path: Path) -> None:
    source, target = _peers(tmp_path)

    async def substituted_ack(packet: AgentMessagePacket) -> AgentMessagePacket:
        return replace(target.receive(packet), sender="laptop-air")

    with pytest.raises(PeerContractError, match="different target or node"):
        await source.send(_SLOT, AGENT, _BIRTH, 1, "only effect", substituted_ack)
    assert source.has_pending(_SLOT)


@pytest.mark.parametrize("sender,generation", [("laptop-air", 0), ("mini", 1)])
def test_machine_receiver_requires_an_admitted_source_and_current_target(
    tmp_path: Path, sender: str, generation: int
) -> None:
    _, target = _peers(tmp_path)
    request = MachineScheduleSend(
        schedule=17,
        generation=generation,
        nominal_fire_at=_SLOT.nominal_fire_at_iso,
        caller_birth=_BIRTH,
        ordinal=1,
        wake=ScheduleWake(agent=AGENT, content="refused effect"),
    )
    packet = AgentMessagePacket(sender, "air", AGENT, MACHINE_SUBMIT, request.wire())
    with pytest.raises((PrincipalNotAuthorizedError, NotCurrentHostError)):
        _ = target.receive(packet)
    target_db = target.writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with read_transaction(target_db, timeout_s=2) as conn:
        assert not read_inbound_facts(conn, AGENT, after_id=0, limit=3)
