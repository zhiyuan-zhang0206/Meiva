from __future__ import annotations

from collections.abc import Iterator
from typing import Any, cast

import pytest

from base.agents.context import MeivaContext
from base.agents.incarnation.host_sdk import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    SpawnAccepted,
    SpawnAgent,
)
from base.agents.model.overlay_validation import InvalidConfigOverlay
from base.api_contracts.agent_contract import Harness
from meiva import agents
from meiva.tests.fixtures.host_sdk import bound_host


def _answer(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    assert isinstance(request, SpawnAgent), request
    return SpawnAccepted(alias=42)


@pytest.fixture
def host_requests(sdk_environment: MeivaContext) -> Iterator[list[HostSDKRequest]]:
    with bound_host(_answer) as stub:
        yield stub.requests


def test_spawn_sends_the_requested_harness(host_requests: list[HostSDKRequest]) -> None:
    assert (
        agents.spawn(
            config_overlay={
                "harness": "codex",
                "llm_model": "gpt-6.2-sol",
                "reasoning_effort": "medium",
            },
            machine="test-machine",
        )
        == 42
    )
    assert host_requests == [
        SpawnAgent(
            harness=Harness.CODEX,
            model="gpt-6.2-sol",
            reasoning_effort="medium",
            machine="test-machine",
        )
    ]


def test_spawn_omits_an_unspecified_harness(host_requests: list[HostSDKRequest]) -> None:
    _ = agents.spawn(config_overlay={"llm_model": "deepseek-flash", "reasoning_effort": "max"})
    [request] = host_requests
    assert isinstance(request, SpawnAgent) and request.harness is None


def test_spawn_accepts_every_harness_name(host_requests: list[HostSDKRequest]) -> None:
    for harness in Harness:
        _ = agents.spawn(config_overlay={"harness": harness.value, "llm_model": "deepseek-flash"})
    assert [cast("SpawnAgent", request).harness for request in host_requests] == list(Harness)


@pytest.mark.parametrize("bad", ["claude-code", "", None, 7, Harness])
def test_spawn_refuses_an_unknown_harness_before_the_request(
    host_requests: list[HostSDKRequest], bad: object
) -> None:
    with pytest.raises(InvalidConfigOverlay, match="overlay key 'harness'"):
        agents.spawn(config_overlay={"harness": bad}, machine="test-machine")
    assert host_requests == []


def test_spawn_has_no_harness_parameter(host_requests: list[HostSDKRequest]) -> None:
    with pytest.raises(TypeError, match="harness"):
        cast("Any", agents.spawn)(harness="codex", machine="test-machine")


@pytest.mark.parametrize("overlay", [None, {}, {"llm_model": ""}, {"llm_model": " "}])
def test_fresh_spawn_requires_a_model_before_the_request(
    host_requests: list[HostSDKRequest], overlay: dict[str, object] | None
) -> None:
    with pytest.raises(ValueError, match="model-and-provider-policy") as error:
        agents.spawn(config_overlay=overlay)
    assert 'config_overlay={"harness": "meiva", "llm_model": "deepseek-flash", ' in str(error.value)
    assert host_requests == []
