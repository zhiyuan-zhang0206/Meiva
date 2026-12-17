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
    policy = ResidentPolicy(idle_ttl_seconds=100.0, size=32)
    residents = (
        _state(A, 0.0),
        _state(B, 0.0, work=True),
        _state(C, 0.0, in_turn=True),
        _state(D, 950.0),
    )
    assert evictions(residents, policy, now=1000.0) == (A,)


def test_the_size_bound_takes_idle_residents_first_and_busy_ones_last() -> None:
    policy = ResidentPolicy(idle_ttl_seconds=10_000.0, size=2)
    residents = (
        _state(A, 1.0, work=True),
        _state(B, 3.0),
        _state(C, 2.0),
        _state(D, 4.0, in_turn=True),
    )
    assert evictions(residents, policy, now=5.0) == (C, B)
    assert evictions((*residents, _state(UUID(int=9), 0.5)), policy, now=5.0) == (
        UUID(int=9),
        C,
        B,
    )
    assert evictions(residents, ResidentPolicy(10_000.0, size=1), now=5.0) == (C, B, A)


@pytest.mark.parametrize(
    ("ttl", "size"), [(-1.0, 1), (float("inf"), 1), (float("nan"), 1), (1.0, 0)]
)
def test_the_policy_rejects_unbounded_values(ttl: float, size: int) -> None:
    with pytest.raises(ValueError, match="resident"):
        _ = ResidentPolicy(ttl, size)
