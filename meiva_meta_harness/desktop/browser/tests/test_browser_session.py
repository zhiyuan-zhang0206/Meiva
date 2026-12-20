"""Unit tests for meiva_meta_harness/desktop/browser.session — the CDP call helpers."""

from __future__ import annotations

import itertools
import json
from typing import Any

import pytest

from meiva_meta_harness.desktop.browser import session as sess


class FakeWS:
    """A websocket that answers queued CDP responses and records requests."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.sent: list[dict[str, Any]] = []

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        return json.dumps(self._responses.pop(0))


async def test_cdp_call_raises_on_protocol_error() -> None:
    ws: Any = FakeWS([{"id": 1, "error": {"code": -32601, "message": "not found"}}])
    with pytest.raises(RuntimeError, match=r"CDP Target\.closeTarget failed"):
        await sess.cdp_call(ws, itertools.count(1), "Target.closeTarget", {}, sess.NOTHING)


async def test_cdp_call_skips_events_until_its_answer() -> None:
    seen: list[dict[str, object]] = []
    ws: Any = FakeWS([{"method": "Target.targetCreated"}, {"id": 1, "result": {"targetId": "t"}}])
    created = await sess.cdp_call(
        ws, itertools.count(1), "Target.createTarget", {}, sess.CREATED, observe=seen.append
    )
    assert created == {"targetId": "t"}
    assert seen == [{"method": "Target.targetCreated"}]
    assert ws.sent == [{"id": 1, "method": "Target.createTarget", "params": {}}]
