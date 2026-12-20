from uuid import UUID

import pytest

from meiva_meta_harness.browser_http.contracts.schedules import HostScheduleTarget, schedule_key

_AGENT = "0198c1a0-0000-7000-8000-000000000001"


@pytest.mark.parametrize(
    "key",
    ["ubuntu:machine::2", f"host:with:colons:local_agent:{_AGENT}:7"],
)
def test_a_schedule_key_round_trips_through_its_target(key: str) -> None:
    target = HostScheduleTarget.from_key(key)
    assert target.key == key


def test_a_local_agent_key_names_the_agent_and_the_host_keeps_its_colons() -> None:
    target = HostScheduleTarget.from_key(f"a:b:local_agent:{_AGENT}:7")
    assert (target.host, target.scope, target.scope_agent, target.id) == (
        "a:b",
        "local_agent",
        UUID(_AGENT),
        7,
    )
    assert schedule_key("a:b", "local_agent", 7, _AGENT) == target.key


@pytest.mark.parametrize(
    "key", ["ubuntu:machine::x", "ubuntu:weekly::2", "ubuntu:local_agent::2", "nope"]
)
def test_a_malformed_schedule_key_is_refused(key: str) -> None:
    with pytest.raises(ValueError):
        _ = HostScheduleTarget.from_key(key)
