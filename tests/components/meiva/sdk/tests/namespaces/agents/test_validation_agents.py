"""Argument validation of the `meiva.agents` entry points."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any, cast
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from meiva import agents
from meiva.sdk_surface import process_context
from meiva.support.context import MeivaContext
from meiva.support.host_sdk import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    SendDelivered,
    SendToAgent,
    SpawnAccepted,
    SpawnAgent,
)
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
    def test_spawn_prompt_unwraps_before_the_host_call(
        self, host_requests: list[HostSDKRequest]
    ) -> None:
        result = agents.spawn(
            config_overlay={"llm_model": "deepseek-flash", "reasoning_effort": "max"},
            prompt=("hello",),  # pyright: ignore[reportArgumentType]
            machine="test-machine",
            label="  worker  ",
        )
        assert result == agents.SpawnedAgent(uuid=_CHILD, alias=42)
        assert host_requests == [
            SpawnAgent(
                prompt="hello",
                label="worker",
                model="deepseek-flash",
                reasoning_effort="max",
                machine="test-machine",
            )
        ]

    @pytest.mark.parametrize(
        ("kwargs", "exc"),
        [
            pytest.param({}, TypeError, id="missing-label"),
            pytest.param({"label": None}, TypeError, id="none-label"),
            pytest.param({"label": ""}, ValueError, id="empty-label"),
            pytest.param({"label": "   "}, ValueError, id="whitespace-label"),
            pytest.param({"label": "bad\nlabel"}, ValueError, id="control-char-label"),
            pytest.param({"label": "x" * 257}, ValueError, id="too-long-label"),
        ],
    )
    def test_spawn_requires_non_empty_valid_label(
        self, host_requests: list[HostSDKRequest], kwargs: dict[str, object], exc: type[Exception]
    ) -> None:
        with pytest.raises(exc):
            cast("Any", agents.spawn)(
                prompt="goal",
                config_overlay={"llm_model": "deepseek-flash"},
                **kwargs,
            )
        assert host_requests == []

    @pytest.mark.parametrize(
        "prompt",
        [
            pytest.param(("a", "b"), id="multi-element-tuple"),
            pytest.param(["a", "b"], id="multi-element-list"),
        ],
    )
    def test_spawn_prompt_multi_element_type_errors(
        self, host_requests: list[HostSDKRequest], prompt: object
    ) -> None:
        with pytest.raises(TypeError, match="prompt must be a string"):
            agents.spawn(
                prompt=prompt,  # pyright: ignore[reportArgumentType]
                label="worker",
            )
        assert host_requests == []

    def test_send_message_content_unwraps(self, host_requests: list[HostSDKRequest]) -> None:
        agents.send_message(7, ("hi",), operation_key="op-1")  # pyright: ignore[reportArgumentType]
        assert host_requests == [SendToAgent(target=7, operation_key="op-1", content="hi")]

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
            agents.send_message(7, "hi", operation_key="op-bad", delivery=cast(Any, "later"))
        assert host_requests == []

    def test_send_message_multi_element_type_errors(
        self, host_requests: list[HostSDKRequest]
    ) -> None:
        with pytest.raises(TypeError, match="content must be a string"):
            agents.send_message(7, ("a", "b"))  # pyright: ignore[reportArgumentType]
        assert host_requests == []

    @pytest.mark.parametrize(
        ("call", "match"),
        [
            pytest.param(
                lambda: agents.list_agents(display_to_user="false"),  # pyright: ignore[reportArgumentType]
                "display_to_user must be bool",
                id="list-agents-display-to-user",
            ),
            pytest.param(
                lambda: agents.interrupt(cast(Any, ("7",)), "why"),
                "agent_id must be int",
                id="interrupt",
            ),
            pytest.param(
                lambda: agents.get_status(("7",)),  # pyright: ignore[reportArgumentType]
                "agent_id must be int",
                id="get_status",
            ),
        ],
    )
    def test_agent_ids_never_unwrap(
        self, host_requests: list[HostSDKRequest], call: Any, match: str
    ) -> None:
        with pytest.raises(TypeError, match=match):
            call()
        assert host_requests == []


def test_a_process_without_a_host_connection_is_refused(sdk_environment: MeivaContext) -> None:
    process_context.bind_context(replace(sdk_environment, environ={}))
    try:
        with pytest.raises(
            RuntimeError, match=r"meiva\.agents\.spawn requires an active node host"
        ):
            agents.spawn(
                prompt="goal", config_overlay={"llm_model": "deepseek-flash"}, label="worker"
            )
    finally:
        process_context.bind_context(sdk_environment)
