from __future__ import annotations

from collections.abc import Iterator
from uuid import UUID

import pytest

from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SpawnAccepted,
    SpawnAgent,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from meiva import agents
from meiva.agents.overlay_columns import InvalidConfigOverlay
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.tests.fixtures.host_sdk import bound_host

_CHILD = UUID("0190a000-0000-7000-8000-000000000042")


def _answer(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    assert isinstance(request, SpawnAgent), request
    return SpawnAccepted(agent=_CHILD, alias=42)


@pytest.fixture
def host_requests(sdk_environment: MeivaContext) -> Iterator[list[HostSDKRequest]]:
    with bound_host(_answer) as stub:
        yield stub.requests


def test_spawn_sends_the_requested_harness(host_requests: list[HostSDKRequest]) -> None:
    assert agents.spawn(
        config_overlay={
            "harness": "codex",
            "llm_model": "gpt-6.2-sol",
            "reasoning_effort": "medium",
        },
        machine="test-machine",
        label="worker",
    ) == agents.SpawnedAgent(uuid=_CHILD, alias=42)
    assert host_requests == [
        SpawnAgent(
            label="worker",
            harness=Harness.CODEX,
            model="gpt-6.2-sol",
            reasoning_effort="medium",
            machine="test-machine",
        )
    ]


def test_spawn_refuses_an_unknown_harness_before_the_request(
    host_requests: list[HostSDKRequest],
) -> None:
    bad = "claude-code"
    with pytest.raises(InvalidConfigOverlay, match="overlay key 'harness'"):
        agents.spawn(config_overlay={"harness": bad}, machine="test-machine", label="worker")
    assert host_requests == []


def test_fresh_spawn_requires_a_model_before_the_request(
    host_requests: list[HostSDKRequest],
) -> None:
    overlay = None
    with pytest.raises(ValueError, match="model-and-provider-policy") as error:
        agents.spawn(config_overlay=overlay, label="worker")
    assert 'config_overlay={"harness": "meiva", "llm_model": "deepseek-flash", ' in str(error.value)
    assert host_requests == []
