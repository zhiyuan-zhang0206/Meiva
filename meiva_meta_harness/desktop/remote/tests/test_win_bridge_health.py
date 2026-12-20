from __future__ import annotations

import json
from pathlib import Path

import httpx

from base.api_contracts.host.status import RemoteBridgeHealth
from meiva_meta_harness.desktop.remote.win_bridge import probe_win_bridge_health

_CASES = json.loads(
    (
        Path(__file__).resolve().parents[4]
        / "base"
        / "api_contracts"
        / "tests"
        / "fixtures"
        / "computer_wire_cases.json"
    ).read_text(encoding="utf-8")
)


def test_probe_health_returns_the_shared_contract() -> None:
    payload = _CASES["remote_health"][0]
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=payload))
    )
    try:
        health = probe_win_bridge_health("http://127.0.0.1:18792", client=client)
    finally:
        client.close()
    assert health == RemoteBridgeHealth.model_validate(payload)


def test_probe_health_rejects_a_malformed_body() -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"ok": True, "extra": 1})
        )
    )
    try:
        assert probe_win_bridge_health("http://127.0.0.1:18792", client=client) is None
    finally:
        client.close()
