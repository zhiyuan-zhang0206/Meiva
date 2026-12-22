from __future__ import annotations

from collections.abc import Iterator
from typing import Any, cast
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from meiva import agents
from meiva.support.context import MeivaContext
from meiva.support.host_sdk import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    SpawnAccepted,
    SpawnAgent,
)
from meiva.support.model.overlay_columns import InvalidConfigOverlay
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


def test_spawn_omits_an_unspecified_harness(host_requests: list[HostSDKRequest]) -> None:
    _ = agents.spawn(
        config_overlay={"llm_model": "deepseek-flash", "reasoning_effort": "max"},
        label="worker",
    )
    [request] = host_requests
    assert isinstance(request, SpawnAgent) and request.harness is None


def test_spawn_accepts_every_harness_name(host_requests: list[HostSDKRequest]) -> None:
    for harness in Harness:
        _ = agents.spawn(
            config_overlay={"harness": harness.value, "llm_model": "deepseek-flash"},
            label="worker",
        )
    assert [cast("SpawnAgent", request).harness for request in host_requests] == list(Harness)


@pytest.mark.parametrize("bad", ["claude-code", "", None, 7, Harness])
def test_spawn_refuses_an_unknown_harness_before_the_request(
    host_requests: list[HostSDKRequest], bad: object
) -> None:
    with pytest.raises(InvalidConfigOverlay, match="overlay key 'harness'"):
        agents.spawn(config_overlay={"harness": bad}, machine="test-machine", label="worker")
    assert host_requests == []


def test_spawn_has_no_harness_parameter(host_requests: list[HostSDKRequest]) -> None:
    with pytest.raises(TypeError, match="harness"):
        cast("Any", agents.spawn)(harness="codex", machine="test-machine", label="worker")


@pytest.mark.parametrize("overlay", [None, {}, {"llm_model": ""}, {"llm_model": " "}])
def test_fresh_spawn_requires_a_model_before_the_request(
    host_requests: list[HostSDKRequest], overlay: dict[str, object] | None
) -> None:
    with pytest.raises(ValueError, match="model-and-provider-policy") as error:
        agents.spawn(config_overlay=overlay, label="worker")
    assert 'config_overlay={"harness": "meiva", "llm_model": "deepseek-flash", ' in str(error.value)
    assert host_requests == []
