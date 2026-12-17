import time
from dataclasses import replace

import httpx
import pytest

from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.context.gateway_client.transport import GatewayTransportInputs, post


def test_partial_context_refuses_missing_transport_inputs() -> None:
    with pytest.raises(TypeError, match="max_retries_reader"):
        post("/api/x", context=MeivaContext())


def test_input_construction_retains_readers_without_evaluating_them() -> None:
    def unexpected() -> float:
        raise AssertionError("transport construction must not read policy")

    inputs = GatewayTransportInputs(
        max_retries_reader=lambda: int(unexpected()),
        retry_delay_reader=unexpected,
        memory_deadline_reader=unexpected,
    )
    assert replace(inputs) == inputs


def test_attempt_count_is_read_once_and_each_backoff_reads_the_current_delay() -> None:
    values: dict[str, float] = {"attempts": 3, "delay": 0.01}
    trace: list[str] = []
    arrivals: list[float] = []

    def attempts() -> int:
        trace.append("attempts")
        return int(values["attempts"])

    def delay() -> float:
        trace.append("delay")
        return values["delay"]

    inputs = GatewayTransportInputs(
        max_retries_reader=attempts,
        retry_delay_reader=delay,
        memory_deadline_reader=lambda: 15.0,
    )
    context = MeivaContext(
        clients=ClientSet(
            gateway_url="http://host.test",
            gateway=lambda url: httpx.Client(base_url=url, transport=httpx.MockTransport(answer)),
            factories={GatewayTransportInputs: lambda: inputs},
        )
    )
    sends = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        sends += 1
        arrivals.append(time.monotonic())
        trace.append("send")
        values["attempts"] = 1
        if sends < 3:
            values["delay"] = sends * 0.02
            raise httpx.ConnectError("retry this attempt", request=request)
        return httpx.Response(200)

    try:
        assert post("/api/x", context=context).status_code == 200
    finally:
        context.clients.close()
    assert sends == 3
    first_wait, second_wait = arrivals[1] - arrivals[0], arrivals[2] - arrivals[1]
    assert first_wait >= 0.02 - 0.005
    assert second_wait >= 0.04 * 2 - 0.005
    assert trace == ["attempts", "send", "delay", "send", "delay", "send"]
