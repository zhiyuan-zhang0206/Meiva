from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_local
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_settle import settle_unresolved
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnInput,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _now() -> datetime:
    return datetime(2026, 12, 14, tzinfo=UTC)


def _host(path: Path) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(exist_ok=True)
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    config = HostLocalNode(path, path / "node.db", log, "mini", False, 2, Lock())
    return HostLocalWrites(config, lambda _, target: target == AGENT, _Wake())


def _inbound(text: str) -> InboundRequest:
    return InboundRequest(
        AGENT, 0, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
    )


async def _uncertain_turn(writes: HostLocalWrites) -> tuple[HostTurnExecutor, HostTurnRecord]:
    _ = writes.accept(_inbound("stuck")).receipt

    async def lost(_turn: HostTurnInput) -> HostTurnResult:
        raise RuntimeError("lost connection")

    turns = HostTurnExecutor(writes, lost, _now, isolate_writer=_writer_survives)
    stuck = await turns.run_next(AGENT)
    assert stuck is not None
    assert stuck.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert stuck.failure_reason is HostTurnFailure.EXECUTION_UNCERTAIN
    return turns, stuck


async def test_settle_unresolved_frees_a_generation_zero_agent(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    writes.append_membership(signed_membership())
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    turns, stuck = await _uncertain_turn(writes)
    assert stuck.generation == 0
    queued = writes.accept(_inbound("queued behind the stuck turn")).receipt

    preview = settle_unresolved(turns, AGENT, stuck.inbox_id, dry_run=True)
    assert preview.status is HostTurnStatus.FAILED
    assert turns.read(AGENT, stuck.inbox_id) == stuck

    settled = settle_unresolved(turns, AGENT, stuck.inbox_id)
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED
    with pytest.raises(LookupError):
        _ = settle_unresolved(turns, AGENT, stuck.inbox_id)

    claimed: list[int] = []

    async def next_turn(turn: HostTurnInput) -> HostTurnResult:
        claimed.append(turn.inbound.receipt.inbox_id)
        raise RuntimeError("probe only")

    follow = HostTurnExecutor(writes, next_turn, _now)
    _ = await follow.run_next(AGENT)
    assert claimed == [queued.inbox_id]


async def test_settle_unresolved_rejects_an_unknown_turn(
    tmp_path: Path,
) -> None:
    writes = _host(tmp_path.resolve())
    writes.append_membership(signed_membership())
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    turns, stuck = await _uncertain_turn(writes)
    with pytest.raises(HostTurnNotFoundError):
        _ = settle_unresolved(turns, AGENT, stuck.inbox_id + 50)
    assert turns.read(AGENT, stuck.inbox_id) == stuck


# meiva:note
# A quarantined turn keeps its exit after the agent's placement moves on (here: away to air and
# back): settle names the turn by inbox id alone and never compares placement generations.
async def test_settle_frees_a_turn_claimed_under_an_earlier_placement(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    writes.append_membership(signed_membership())
    origin = signed_origin()
    writes.activate(AGENT, (origin,))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    turns, stuck = await _uncertain_turn(writes)
    away = signed_handoff(origin, "air")
    writes.activate(AGENT, (origin, away, signed_handoff(away, "mini")))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    with writes.local_turn_transaction(AGENT, write=False) as (_, state):
        assert (stuck.generation, state.placement.generation) == (0, 2)
    settled = settle_unresolved(turns, AGENT, stuck.inbox_id)
    assert (settled.status, settled.failure_reason) == (
        HostTurnStatus.FAILED,
        HostTurnFailure.INTERRUPTED,
    )


async def _writer_survives(_agent: UUID) -> bool:
    """An old provider writer survives isolation: the one state that quarantines a turn."""
    return False
