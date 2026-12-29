import inspect
from collections.abc import Iterator

import pytest

import meiva
import meiva.agents
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SpawnAccepted,
    SpawnAgent,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.tests.agent_ids import agent_uuid
from meiva.tests.fixtures.host_sdk import bound_host
from meiva_harness.features.fleet.tests.registry_support import (
    installed_fleet_surface,
)


@pytest.fixture
def load_activity_plugin() -> Iterator[None]:
    with installed_fleet_surface():
        yield


def _spawned(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    assert isinstance(request, SpawnAgent)
    return SpawnAccepted(agent=agent_uuid(42), alias=42)


def test_fleet_spawn_reaches_the_host_with_its_child_profile(load_activity_plugin: None) -> None:
    with bound_host(_spawned) as host:
        spawned = meiva.agents.spawn(
            config_overlay={
                "harness": "codex",
                "llm_model": "gpt-6.2-sol",
                "reasoning_effort": "medium",
            },
            prompt="one goal",
            label="worker",
        )
    assert (spawned.uuid, spawned.alias) == (agent_uuid(42), 42)
    [sent] = host.requests
    assert isinstance(sent, SpawnAgent)
    assert (sent.model, sent.reasoning_effort, sent.label) == (
        "gpt-6.2-sol",
        "medium",
        "worker",
    )
    assert "idempotency_key" not in inspect.signature(meiva.agents.spawn).parameters
