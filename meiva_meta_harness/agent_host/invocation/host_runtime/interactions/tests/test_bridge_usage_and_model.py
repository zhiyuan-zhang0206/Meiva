"""Tests for Bridge usage ledger ingestion and model/effort observation callbacks."""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
from fastapi import FastAPI

from base.api_contracts.external_bridge.wire import (
    BRIDGE_EVENTS,
    PAIRING_HEADER,
    BridgeBinding,
    BridgeEvent,
    BridgePayload,
    BridgeStatus,
    BridgeUsage,
)
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.service import (
    HostBridgeProtocol,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.usage_ledger import (
    HostUsageLedgerService,
)
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER

_SCOPE = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    generation=1,
    provider="antigravity",
    native_session_id="fixture-cascade",
)
_AUTH = {"Authorization": "Bearer daemon-token", PAIRING_HEADER: "daemon-pairing"}


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _authenticate(token: str) -> str:
    if f"Bearer {token}" != _AUTH["Authorization"]:
        raise BridgeRequestError(401, "unauthorized", "Invalid Bridge daemon token")
    return "daemon-id"


def _authorize(binding: BridgeBinding, daemon: str, pairing: str) -> None:
    if (
        daemon != "daemon-id"
        or pairing != "daemon-pairing"
        or binding.agent_uuid != _SCOPE.agent_uuid
        or binding.binding_id != _SCOPE.binding_id
        or binding.generation != _SCOPE.generation
        or binding.provider != _SCOPE.provider
        or binding.native_session_id != _SCOPE.native_session_id
    ):
        raise BridgeRequestError(403, "binding_forbidden", "Binding not authorized")


def _fixture(
    path: Path,
    *,
    on_model_observed: Callable[[UUID, str | None, str | None], bool] | None = None,
) -> tuple[httpx.AsyncClient, HostLocalWrites]:
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    (path / str(AGENT)).mkdir()
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _NoWake())
    writes.activate(AGENT)
    record_local(node.host_db, node.local_node, AGENT)
    hub = EventHub(clock=lambda: datetime(2026, 12, 20, tzinfo=UTC))
    app = FastAPI()
    app.include_router(
        create_bridge_router(
            HostBridgeProtocol(
                writes,
                _authenticate,
                _authorize,
                on_model_observed=on_model_observed,
            ),
            hub,
        )
    )
    return (
        httpx.AsyncClient(
            base_url="http://host", transport=httpx.ASGITransport(app=app), headers=_AUTH
        ),
        writes,
    )


def _event(seq: int, payload: BridgePayload) -> BridgeEvent:
    return BridgeEvent(
        binding_id=_SCOPE.binding_id,
        generation=_SCOPE.generation,
        event_id=str(seq),
        seq=seq,
        payload=payload,
    )


async def _post(client: httpx.AsyncClient, body: Mapping[str, object]) -> httpx.Response:
    return await client.post(BRIDGE_EVENTS, json={**_SCOPE.model_dump(mode="json"), **body})


async def _events(client: httpx.AsyncClient, *events: BridgeEvent) -> httpx.Response:
    return await _post(client, {"events": [e.model_dump(mode="json") for e in events]})


async def test_bridge_usage_ingests_idempotently_and_queries_activity(tmp_path: Path) -> None:
    client, writes = _fixture(tmp_path)
    usage_1 = BridgeUsage(
        call_id="agy:fixture-cascade:0",
        occurred_at="2026-12-21T18:00:00+00:00",
        model="gemini-4-neon-high",
        input_tokens=1500,
        output_tokens=120,
        cache_read_tokens=500,
        reasoning_tokens=45,
    )
    usage_dup = usage_1.model_copy(update={"input_tokens": 9999})
    usage_2 = BridgeUsage(
        call_id="agy:fixture-cascade:512",
        occurred_at="2026-12-21T18:05:00+00:00",
        model="gemini-4-neon-low",
        input_tokens=800,
        output_tokens=40,
        cache_read_tokens=0,
        reasoning_tokens=0,
    )
    async with client:
        assert (await _events(client, _event(1, usage_1), _event(2, usage_2))).json() == {
            "watermark": 2
        }
        assert (await _events(client, _event(3, usage_dup))).json() == {"watermark": 3}
        bad_ts = {
            **usage_1.model_dump(mode="json"),
            "call_id": "agy:fixture-cascade:999",
            "occurred_at": "2026-12-21T18:05:00",
        }
        assert (
            await _post(
                client,
                {
                    "events": [
                        {
                            "binding_id": _SCOPE.binding_id,
                            "generation": _SCOPE.generation,
                            "event_id": "bad-ts",
                            "seq": 4,
                            "payload": bad_ts,
                        }
                    ]
                },
            )
        ).status_code == 400
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = conn.execute(
            "SELECT call_id, billing_mode, model, tokens_in, tokens_out, cache_read, "
            "tokens_reasoning FROM host_llm_usage_ledger ORDER BY call_id"
        ).fetchall()
        assert rows == [
            ("agy:fixture-cascade:0", "subscription", "gemini-4-neon", 1500, 120, 500, 45),
            ("agy:fixture-cascade:512", "subscription", "gemini-4-neon", 800, 40, 0, 0),
        ]
    ledger = HostUsageLedgerService(
        writes, now=lambda: datetime(2026, 12, 21, 18, 10, tzinfo=UTC), lookup_alias=lambda _a: 18
    )
    stats = ledger.query_activity(AGENT, hours=None)
    assert stats.agent_id == 18
    assert stats.cost.llm_calls == 2
    assert stats.cost.tokens_in == 2300
    assert stats.cost.tokens_out == 160
    assert stats.cost.tokens_cached == 500
    assert stats.cost.tokens_reasoning == 45
    assert stats.cost.cost_usd_api == 0.0


async def test_bridge_status_model_updates_callback_and_validates_effort(tmp_path: Path) -> None:
    observed: list[tuple[UUID, str | None, str | None]] = []

    def on_model(agent: UUID, model: str | None, effort: str | None) -> bool:
        observed.append((agent, model, effort))
        return True

    client, _writes = _fixture(tmp_path, on_model_observed=on_model)
    async with client:
        assert (
            await _events(
                client,
                _event(
                    1,
                    BridgeStatus(status="idle", model="gemini-4-neon", reasoning_effort="high"),
                ),
                _event(2, BridgeStatus(status="unavailable")),
            )
        ).status_code == 200
        assert (
            await _events(
                client,
                _event(
                    3,
                    BridgeStatus(
                        status="running", model="gemini-pro-orchestrator", reasoning_effort=None
                    ),
                ),
            )
        ).status_code == 200
        assert (
            await _post(
                client,
                {
                    "events": [
                        {
                            "binding_id": _SCOPE.binding_id,
                            "generation": _SCOPE.generation,
                            "event_id": "bad-effort",
                            "seq": 4,
                            "payload": {
                                "kind": "status",
                                "status": "idle",
                                "model": "gemini-4-neon",
                                "reasoning_effort": "bogus",
                            },
                        }
                    ]
                },
            )
        ).status_code == 400
    assert observed == [
        (AGENT, "gemini-4-neon", "high"),
        (AGENT, "gemini-pro-orchestrator", None),
    ]
