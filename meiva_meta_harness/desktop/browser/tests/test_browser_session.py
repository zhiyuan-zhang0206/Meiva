"""Unit tests for meiva_meta_harness/desktop/browser.session — the CDP call helpers."""

from __future__ import annotations

import itertools
import json
from typing import cast

import pytest
from websockets.asyncio.client import ClientConnection

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.desktop.browser import session as sess


class FakeWS:
    """A websocket that answers queued CDP responses and records requests."""

    def __init__(self, responses: list[dict[str, object]]) -> None:
        self._responses = list(responses)
        self.sent: list[dict[str, object]] = []

    async def send(self, data: str) -> None:
        parsed = object_of(json.loads, data)
        assert is_object_dict(parsed)
        self.sent.append(parsed)

    async def recv(self) -> str:
        return json.dumps(self._responses.pop(0))


async def test_cdp_call_raises_on_protocol_error() -> None:
    ws = FakeWS([{"id": 1, "error": {"code": -32601, "message": "not found"}}])
    with pytest.raises(RuntimeError, match=r"CDP Target\.closeTarget failed"):
        await sess.cdp_call(
            cast("ClientConnection", ws), itertools.count(1), "Target.closeTarget", {}, sess.NOTHING
        )


async def test_cdp_call_skips_events_until_its_answer() -> None:
    ws = FakeWS([{"method": "Target.targetCreated"}, {"id": 1, "result": {"targetId": "t"}}])
    created = await sess.cdp_call(
        cast("ClientConnection", ws), itertools.count(1), "Target.createTarget", {}, sess.CREATED
    )
    assert created == {"targetId": "t"}
    assert ws.sent == [{"id": 1, "method": "Target.createTarget", "params": {}}]
