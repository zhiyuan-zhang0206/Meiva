"""Argument validation of the `meiva.agents` entry points."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Literal, cast
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SendDelivered,
    SendToAgent,
    SpawnAccepted,
    SpawnAgent,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from meiva import agents
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.tests.fixtures.host_sdk import bound_host

pytestmark = pytest.mark.usefixtures("sdk_model_owner")

_CHILD = UUID("0190a000-0000-7000-8000-000000000042")


def _answer(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    if isinstance(request, SpawnAgent):
        return SpawnAccepted(agent=_CHILD, alias=42)
    if isinstance(request, SendToAgent):
        return SendDelivered()
    raise AssertionError(f"invalid input reached the host: {request!r}")


@pytest.fixture
def host_requests(sdk_environment: MeivaContext) -> Iterator[list[HostSDKRequest]]:
    with bound_host(_answer) as stub:
        yield stub.requests


class TestAgentsEntries:
    def test_spawn_requires_non_empty_valid_label(
        self, host_requests: list[HostSDKRequest]
    ) -> None:
        with pytest.raises(ValueError):
            _ = agents.spawn(
                prompt="goal",
                config_overlay={"llm_model": "deepseek-flash"},
                label="   ",
            )
        assert host_requests == []

    def test_send_message_forwards_delivery_choice(
        self, host_requests: list[HostSDKRequest]
    ) -> None:
        agents.send_message(7, "hi", operation_key="op-steer", delivery="steer")
        agents.send_message(7, "hi", operation_key="op-queue", delivery="queue")
        agents.send_message(7, "hi", operation_key="op-default")
        assert host_requests == [
            SendToAgent(
                target=7, operation_key="op-steer", content="hi", delivery=InboxDelivery.STEER
            ),
            SendToAgent(
                target=7, operation_key="op-queue", content="hi", delivery=InboxDelivery.QUEUE
            ),
            SendToAgent(target=7, operation_key="op-default", content="hi"),
        ]

    def test_send_message_unknown_delivery_fails_before_the_host(
        self, host_requests: list[HostSDKRequest]
    ) -> None:
        with pytest.raises(ValueError, match="delivery must be steer or queue"):
            agents.send_message(
                7,
                "hi",
                operation_key="op-bad",
                delivery=cast("Literal['steer', 'queue']", "later"),
            )
        assert host_requests == []
