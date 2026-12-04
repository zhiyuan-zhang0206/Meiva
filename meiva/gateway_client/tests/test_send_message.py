import json

import httpx
import pytest

from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.context.gateway_client.transport import GatewayTransportInputs
from meiva import gateway_client
from meiva.gateway_client import use_client
from meiva.gateway_client.plans import SEND_TIMEOUT_SECONDS
from meiva.sdk_surface import process_context


def _context(max_retries: int) -> MeivaContext:
    return MeivaContext(
        clients=ClientSet(
            gateway_url="http://gateway",
            factories={
                GatewayTransportInputs: lambda: GatewayTransportInputs(
                    max_retries_reader=lambda: max_retries,
                    retry_delay_reader=lambda: 0.0,
                    memory_deadline_reader=lambda: 1.0,
                )
            },
        )
    )


def test_send_message_forwards_timeout_and_max_attempts_to_transport() -> None:
    captured: list[tuple[str, object, object]] = []

    def capture(request: httpx.Request) -> httpx.Response:
        captured.append(
            (request.url.path, json.loads(request.content), request.extensions.get("timeout"))
        )
        return httpx.Response(200, json={"ok": True})

    context = _context(max_retries=3)
    previous = process_context.bound_context()
    process_context.bind_context(context)
    try:
        with (
            httpx.Client(
                base_url="http://gateway", transport=httpx.MockTransport(capture)
            ) as client,
            use_client(client),
        ):
            gateway_client.send_message(405, content="default", source="schedule:1")
            gateway_client.send_message(
                1818,
                content="bounded",
                source="schedule:1",
                timeout_seconds=20.0,
                max_attempts=1,
            )

        assert len(captured) == 2
        assert captured[0][0] == "/api/agents/405/messages"
        assert captured[0][1] == {"content": "default", "source": "schedule:1"}
        assert captured[0][2] == {
            "connect": SEND_TIMEOUT_SECONDS,
            "read": SEND_TIMEOUT_SECONDS,
            "write": SEND_TIMEOUT_SECONDS,
            "pool": SEND_TIMEOUT_SECONDS,
        }
        assert captured[1][0] == "/api/agents/1818/messages"
        assert captured[1][1] == {"content": "bounded", "source": "schedule:1"}
        assert captured[1][2] == {"connect": 20.0, "read": 20.0, "write": 20.0, "pool": 20.0}
    finally:
        try:
            context.clients.close()
        finally:
            if previous is None:
                process_context.unbind_context()
            else:
                process_context.bind_context(previous)


def test_send_message_max_attempts_limits_http_attempts_on_transient_503() -> None:
    attempts = 0

    def always_503(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={"detail": "busy"})

    context = _context(max_retries=3)
    previous = process_context.bound_context()
    process_context.bind_context(context)
    try:
        with (
            httpx.Client(
                base_url="http://gateway", transport=httpx.MockTransport(always_503)
            ) as client,
            use_client(client),
        ):
            with pytest.raises(httpx.HTTPStatusError):
                gateway_client.send_message(
                    405,
                    content="one-shot",
                    source="schedule:1",
                    timeout_seconds=20.0,
                    max_attempts=1,
                )
            assert attempts == 1

            attempts = 0
            with pytest.raises(httpx.HTTPStatusError):
                gateway_client.send_message(405, content="default-retries", source="schedule:1")
            assert attempts == 3
    finally:
        try:
            context.clients.close()
        finally:
            if previous is None:
                process_context.unbind_context()
            else:
                process_context.bind_context(previous)
