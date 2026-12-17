from uuid import UUID

import pytest

from services.agent_runner.agent_host.invocation.external.resident_policy import (
    ResidentPolicy,
    ResidentState,
    evictions,
)

A, B, C, D = (UUID(int=index) for index in range(1, 5))


def _state(agent: UUID, last_used: float, *, in_turn: bool = False, work: bool = False):
    return ResidentState(agent, last_used, in_turn=in_turn, holds_work=work)


def test_the_idle_ttl_closes_only_residents_without_work_or_a_turn() -> None:
    policy = ResidentPolicy(idle_ttl_seconds=100.0)
    residents = (
        _state(A, 0.0),
        _state(B, 0.0, work=True),
        _state(C, 0.0, in_turn=True),
        _state(D, 950.0),
    )
    assert evictions(residents, policy, now=1000.0) == (A,)


def test_no_count_cap_closes_a_resident_inside_the_ttl() -> None:
    residents = tuple(_state(UUID(int=index), float(index)) for index in range(1, 101))
    assert evictions(residents, ResidentPolicy(idle_ttl_seconds=1800.0), now=200.0) == ()


@pytest.mark.parametrize("ttl", [-1.0, float("inf"), float("nan")])
def test_the_policy_rejects_unbounded_values(ttl: float) -> None:
    with pytest.raises(ValueError, match="resident"):
        _ = ResidentPolicy(ttl)
