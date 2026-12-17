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
    signed_membership,
    signed_origin,
    verify_document,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnGenerationMismatchError,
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
    turns, stuck = await _uncertain_turn(writes)
    assert stuck.generation == 0
    queued = writes.accept(_inbound("queued behind the stuck turn")).receipt

    preview = settle_unresolved(turns, AGENT, stuck.inbox_id, generation=0, dry_run=True)
    assert preview.status is HostTurnStatus.FAILED
    assert turns.read(AGENT, stuck.inbox_id) == stuck

    settled = settle_unresolved(turns, AGENT, stuck.inbox_id, generation=0)
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED
    with pytest.raises(LookupError):
        _ = settle_unresolved(turns, AGENT, stuck.inbox_id, generation=0)

    claimed: list[int] = []

    async def next_turn(turn: HostTurnInput) -> HostTurnResult:
        claimed.append(turn.inbound.receipt.inbox_id)
        raise RuntimeError("probe only")

    follow = HostTurnExecutor(writes, next_turn, _now)
    _ = await follow.run_next(AGENT)
    assert claimed == [queued.inbox_id]


async def test_settle_unresolved_rejects_wrong_generation_and_unknown_turn(
    tmp_path: Path,
) -> None:
    writes = _host(tmp_path.resolve())
    writes.append_membership(signed_membership())
    writes.activate(AGENT, (signed_origin(),))
    turns, stuck = await _uncertain_turn(writes)
    with pytest.raises(HostTurnGenerationMismatchError):
        _ = settle_unresolved(turns, AGENT, stuck.inbox_id, generation=7)
    with pytest.raises(HostTurnNotFoundError):
        _ = settle_unresolved(turns, AGENT, stuck.inbox_id + 50, generation=0)
    assert turns.read(AGENT, stuck.inbox_id) == stuck


async def _writer_survives(_agent: UUID) -> bool:
    """An old provider writer survives isolation: the one state that quarantines a turn."""
    return False
