from uuid import UUID

import pytest

from base.api_contracts.runtime.agent.agent_contract import Harness
from mmhr.agent_host.invocation.external.resident_policy import (
    ResidentPolicy,
    ResidentState,
    evictions,
)

A, B, C, D = (UUID(int=index) for index in range(1, 5))
AGY, CODEX = Harness.ANTIGRAVITY, Harness.CODEX


def _state(
    agent: UUID,
    last_used: float,
    *,
    harness: Harness = AGY,
    in_turn: bool = False,
    work: bool = False,
) -> ResidentState:
    return ResidentState(agent, harness, last_used, in_turn=in_turn, holds_work=work)


def _closed(*residents: ResidentState, keep: dict[Harness, int] | None = None) -> tuple[UUID, ...]:
    policy = ResidentPolicy(idle_ttl_seconds=100.0, keep_open=keep or {})
    return evictions(residents, policy, now=1000.0)


def test_the_idle_ttl_closes_only_residents_without_work_or_a_turn() -> None:
    residents = (
        _state(A, 0.0),
        _state(B, 0.0, work=True),
        _state(C, 0.0, in_turn=True),
        _state(D, 950.0),
    )
    assert _closed(*residents) == (A,)
    assert _closed(*residents, keep={AGY: 0}) == (A,)


def test_a_harness_that_keeps_none_closes_every_expired_resident() -> None:
    assert _closed(_state(B, 2.0), _state(A, 1.0), keep={CODEX: 5}) == (A, B)


def test_a_resident_expires_when_its_idle_time_reaches_the_ttl() -> None:
    assert _closed(_state(A, 900.0), _state(B, 900.1)) == (A,)


@pytest.mark.parametrize("keep", [3, 4])
def test_expired_residents_stay_open_up_to_the_number_kept(keep: int) -> None:
    assert _closed(_state(A, 1.0), _state(B, 2.0), _state(C, 3.0), keep={AGY: keep}) == ()


@pytest.mark.parametrize(("keep", "closed"), [(2, (B,)), (1, (B, C))])
def test_only_the_longest_unused_beyond_the_number_kept_close(
    keep: int, closed: tuple[UUID, ...]
) -> None:
    assert _closed(_state(A, 3.0), _state(B, 1.0), _state(C, 2.0), keep={AGY: keep}) == closed


def test_a_busy_resident_counts_as_open_and_an_idle_one_closes_instead() -> None:
    residents = (_state(A, 1.0, in_turn=True), _state(B, 2.0, work=True), _state(C, 3.0))
    assert _closed(*residents, keep={AGY: 2}) == (C,)
    assert _closed(*residents, keep={AGY: 1}) == (C,)


def test_a_resident_within_the_ttl_stays_open_beyond_the_number_kept() -> None:
    assert _closed(_state(A, 950.0), _state(B, 960.0), keep={AGY: 1}) == ()


def test_each_harness_keeps_its_own_number() -> None:
    residents = (
        _state(A, 1.0),
        _state(B, 2.0),
        _state(C, 3.0, harness=CODEX),
        _state(D, 4.0, harness=CODEX),
    )
    assert _closed(*residents, keep={AGY: 2, CODEX: 1}) == (C,)
    assert _closed(*residents, keep={AGY: 1}) == (A, C, D)


@pytest.mark.parametrize("ttl", [-1.0, float("nan")])
def test_the_policy_rejects_unbounded_values(ttl: float) -> None:
    with pytest.raises(ValueError, match="resident"):
        _ = ResidentPolicy(ttl)


def test_the_policy_rejects_a_negative_number_kept() -> None:
    with pytest.raises(ValueError, match="kept open must be nonnegative"):
        _ = ResidentPolicy(keep_open={AGY: -1})
