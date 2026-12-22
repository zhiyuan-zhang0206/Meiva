"""What Bridge events change besides the timeline: the usage ledger and the Agent's model."""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
from fastapi import FastAPI

from base.api_contracts.external_bridge.wire import (
    BRIDGE_EVENTS,
    BridgeBinding,
    BridgePayload,
    BridgeStatus,
)
from base.lm.harness.antigravity.transcript import app_record_root, record_paths
from base.lm.pricing.archive import load_price_book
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
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER

_SCOPE = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    provider="antigravity",
    native_session_id="fixture-cascade",
)
_NOW = datetime(2026, 12, 21, 18, 10, tzinfo=UTC)
_AUTH = {"Authorization": "Bearer machine-token"}


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _authenticate(token: str) -> None:
    if f"Bearer {token}" != _AUTH["Authorization"]:
        raise BridgeRequestError(401, "unauthorized", "Invalid local Meiva token")


def _authorize(binding: BridgeBinding) -> None:
    if (
        binding.agent_uuid != _SCOPE.agent_uuid
        or binding.binding_id != _SCOPE.binding_id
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
    hub = EventHub(clock=lambda: _NOW)
    app = FastAPI()
    app.include_router(
        create_bridge_router(
            HostBridgeProtocol(
                writes,
                _authenticate,
                _authorize,
                lambda: [_SCOPE],
                RecordedCallBooks(writes, load_price_book(), booked_from=_NOW - timedelta(days=1)),
                lambda: _NOW,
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


async def _post(
    client: httpx.AsyncClient, body: Mapping[str, object], home: Path = Path("/fixture-home")
) -> httpx.Response:
    return await client.post(
        BRIDGE_EVENTS, json={**_SCOPE.model_dump(mode="json"), "record_home": str(home), **body}
    )


async def _events(
    client: httpx.AsyncClient, *events: BridgePayload, home: Path = Path("/fixture-home")
) -> httpx.Response:
    return await _post(client, {"events": [e.model_dump(mode="json") for e in events]}, home)


def _call(tokens_out: int, model: str) -> str:
    row = {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": (_NOW - timedelta(minutes=5)).isoformat(),
        "model": model,
        "input_tokens": 1000,
        "cache_read_tokens": 500,
        "output_tokens": tokens_out,
        "thinking_tokens": 45,
    }
    return json.dumps(row) + "\n"


async def test_events_book_the_calls_of_the_session_and_its_sub_agents(tmp_path: Path) -> None:
    client, writes = _fixture(tmp_path)
    home, child = tmp_path / "home", "fixture-child"
    main, sub = (
        record_paths(app_record_root(home), name)[0] for name in (_SCOPE.native_session_id, child)
    )
    descriptor = main.parent.parent / "subagents" / f"{child}.json"
    for path in (main, sub, descriptor):
        path.parent.mkdir(parents=True, exist_ok=True)
    first = _call(120, "gemini-4-neon-high")
    _ = main.write_text(first, encoding="utf-8")
    async with client:
        assert (await _events(client, BridgeStatus(status="running"), home=home)).status_code == 204
        _ = descriptor.write_text(json.dumps({"conversationId": child}), encoding="utf-8")
        _ = sub.write_text(_call(40, "gemini-4-neon-low"), encoding="utf-8")
        with main.open("a", encoding="utf-8") as record:
            _ = record.write(_call(7, "gemini-4-neon-high"))
        for _attempt in range(2):
            reply = await _events(client, BridgeStatus(status="idle"), home=home)
            assert reply.status_code == 204
        # A record that is not there takes nothing away and stops no event.
        assert (await _events(client, BridgeStatus(status="idle"))).status_code == 204
        relative = await _events(client, BridgeStatus(status="idle"), home=Path("home"))
        assert relative.status_code == 400
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = conn.execute(
            "SELECT call_id, billing_mode, model, tokens_in, tokens_out, cache_read, "
            "tokens_reasoning FROM host_llm_usage_ledger ORDER BY call_id"
        ).fetchall()
    assert rows == [
        ("agy:fixture-cascade:0", "subscription", "gemini-4-neon", 1500, 120, 500, 45),
        (f"agy:fixture-cascade:{len(first)}", "subscription", "gemini-4-neon", 1500, 7, 500, 45),
        (f"agy:{child}:0", "subscription", "gemini-4-neon", 1500, 40, 500, 45),
    ]
    ledger = HostUsageLedgerService(writes, now=lambda: _NOW, lookup_alias=lambda _a: 18)
    stats = ledger.query_activity(AGENT, hours=None)
    assert (stats.agent_id, stats.cost.llm_calls, stats.cost.tokens_out) == (18, 3, 167)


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
                BridgeStatus(status="idle", model="gemini-4-neon", reasoning_effort="high"),
                BridgeStatus(status="unavailable"),
            )
        ).status_code == 204
        assert (
            await _events(
                client,
                BridgeStatus(
                    status="running", model="gemini-pro-orchestrator", reasoning_effort=None
                ),
            )
        ).status_code == 204
        assert (
            await _post(
                client,
                {
                    "events": [
                        {
                            "kind": "status",
                            "status": "idle",
                            "model": "gemini-4-neon",
                            "reasoning_effort": "bogus",
                        }
                    ]
                },
            )
        ).status_code == 400
    assert observed == [
        (AGENT, "gemini-4-neon", "high"),
        (AGENT, "gemini-pro-orchestrator", None),
    ]
