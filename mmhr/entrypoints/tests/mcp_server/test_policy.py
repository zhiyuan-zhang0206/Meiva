from __future__ import annotations

from mmhr.entrypoints.mcp_daemon.planning.policy import RetryPolicy, retry_delay

DEFAULT = RetryPolicy()


# meiva:note
# 3 tries = 2 retries: failed try 0 waits 1 s, failed try 1 waits 2 s, failed try 2 ends.
def test_each_attempt_waits_twice_as_long_and_the_last_try_ends_the_request() -> None:
    assert [retry_delay(DEFAULT, attempt, transport_error=True) for attempt in (0, 1, 2)] == [
        1.0,
        2.0,
        None,
    ]


def test_a_failure_that_is_not_a_transport_error_never_retries() -> None:
    assert [retry_delay(DEFAULT, attempt, transport_error=False) for attempt in (0, 1, 2)] == [
        None,
        None,
        None,
    ]


def test_the_delay_is_capped() -> None:
    policy = RetryPolicy(max_attempts=10, base_delay_s=1.0, max_delay_s=8.0)
    assert [retry_delay(policy, attempt, transport_error=True) for attempt in range(6)] == [
        1.0,
        2.0,
        4.0,
        8.0,
        8.0,
        8.0,
    ]
