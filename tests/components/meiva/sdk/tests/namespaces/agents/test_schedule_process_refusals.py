"""A host schedule process holds only the schedule socket; agent-socket calls are refused by name."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

import pytest

from base.api_contracts.host.capabilities.host_capability_wire import SendFromSchedule
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import SendDelivered
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from meiva import agents, schedules
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.tests.fixtures.host_sdk import bound_host

pytestmark = pytest.mark.usefixtures("sdk_model_owner")


def _unreached(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    raise AssertionError(f"a refused call reached the schedule socket: {request!r}")


@pytest.mark.parametrize(
    ("operation", "call"),
    [
        (
            "meiva.agents.spawn",
            lambda: agents.spawn("work", config_overlay={"llm_model": "m"}, label="worker"),
        ),
        ("meiva.schedules", schedules.list),
    ],
)
def test_agent_socket_calls_fail_fast_in_a_schedule_process(
    sdk_environment: MeivaContext, operation: str, call: Callable[[], object]
) -> None:
    with (
        bound_host(_unreached, schedule=True) as stub,
        pytest.raises(
            RuntimeError, match=rf"^{operation} is not available to host schedule processes$"
        ),
    ):
        call()
    assert stub.requests == []


def test_a_schedule_process_sends_to_a_uuid_or_an_alias(sdk_environment: MeivaContext) -> None:
    named = "0190a000-0000-7000-8000-000000000009"
    with bound_host(lambda _request: SendDelivered(), schedule=True) as stub:
        for target in (named, UUID(named), 9, "9"):
            agents.send_message(target, "tick")
    sent = [r.target for r in stub.requests if isinstance(r, SendFromSchedule)]
    assert sent == [UUID(named), UUID(named), 9, 9]
