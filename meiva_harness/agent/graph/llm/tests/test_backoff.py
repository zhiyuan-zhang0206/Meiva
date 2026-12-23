from __future__ import annotations

from uuid import UUID

import pytest

from meiva_harness.agent.graph.llm._backoff import (
    RETRY_JITTER_SPAN_S,
    Attempt,
    FailedAttempt,
    RetryPolicy,
    assess_failure,
    backoff_wait,
    retry_phase_jitter,
)

# meiva:note
# agent_id.int % 1000 == 0: the transient schedule starts unshifted.
_POLICY = RetryPolicy(
    agent_id=UUID(int=1000),
    max_attempts=6,
    max_total_seconds=420.0,
    initial_interval_seconds=30.0,
    max_interval_seconds=480.0,
)


def _wait(failed: int = 1, *, remaining: float | None = None, jitter: float = 0.0) -> float | None:
    return backoff_wait(failed, _POLICY, remaining_seconds=remaining, jitter_seconds=jitter)


def test_transient_waits_double_from_the_initial_interval() -> None:
    assert [_wait(failed) for failed in (1, 2, 3, 4)] == [30.0, 60.0, 120.0, 240.0]


def test_a_wait_never_exceeds_the_maximum_interval() -> None:
    assert _wait(5) == 480.0
    capped = RetryPolicy(UUID(int=1000), 6, 420.0, 30.0, 100.0)
    assert [
        backoff_wait(f, capped, remaining_seconds=None, jitter_seconds=0.0) for f in (3, 4, 5)
    ] == [
        100.0,
        100.0,
        100.0,
    ]


# meiva:note
# With 1.5s left one second is reserved for the jitter the wait carries, so the base wait is 0.5s and the whole sleep stays inside the budget; at or under a second left there is no jitter and the wait is what remains.
def test_the_last_wait_is_clipped_to_the_remaining_budget() -> None:
    wait = _wait(remaining=1.5, jitter=0.99)
    assert wait is not None and 0.5 <= wait < 1.5
    assert _wait(remaining=0.8, jitter=0.7) == 0.8
    assert _wait(remaining=1.0, jitter=0.7) == 1.0


def test_the_phase_offset_is_stable_per_agent_and_differs_between_agents() -> None:
    assert retry_phase_jitter(UUID(int=11)) == retry_phase_jitter(UUID(int=11))
    assert retry_phase_jitter(UUID(int=11)) != retry_phase_jitter(UUID(int=22))
    for agent_id in (UUID(int=number) for number in (1, 7, 999, 1000, 123456)):
        assert 0.0 <= retry_phase_jitter(agent_id) < RETRY_JITTER_SPAN_S


@pytest.mark.parametrize(
    ("number", "now", "budget_error", "fatal", "expected"),
    [
        (6, 100.0, False, False, FailedAttempt(320.0, "attempts_exhausted")),
        (2, 420.0, False, False, FailedAttempt(0.0, "budget_exhausted")),
        (2, 500.0, True, False, FailedAttempt(-80.0, None)),
    ],
)
def test_a_failed_try_names_the_limit_it_hit(
    number: int, now: float, budget_error: bool, fatal: bool, expected: FailedAttempt
) -> None:
    attempt = Attempt(number, first_started_at=0.0)

    assert assess_failure(attempt, now, _POLICY, budget_error=budget_error, fatal=fatal) == expected
