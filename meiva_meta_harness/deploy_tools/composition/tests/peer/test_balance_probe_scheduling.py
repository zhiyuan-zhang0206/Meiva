import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shlex import quote

import httpx
import pytest

from base.api_contracts.host.status import (
    SubscriptionBalance,
    SubscriptionProvider,
    SubscriptionWindow,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    prepare_host_balances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    PeerBalances,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.host_status import HOST_BALANCES_PEER_PATH, HostStatusPeer
from meiva_meta_harness.fleet.pull import PULL_TIMEOUT_S

_NOW = datetime(2026, 12, 20, tzinfo=UTC)
_ACCOUNT = "managed"
_BEARER = "test-bearer"
_CODEX = SubscriptionWindow(name="primary", remaining_percent=54)
_AGY = SubscriptionWindow(group="gemini", name="session", remaining_percent=62)


def _peer(client: httpx.AsyncClient, node: str = "mini") -> HostStatusPeer:
    exchange = AgentMessagePeerExchange(
        client, lambda target: httpx.URL(f"http://{target}"), bearer_token=_BEARER
    )
    return HostStatusPeer(node, frozenset({"air", "mini", "zulu"}), exchange, lambda: _NOW)


def _reading(
    provider: SubscriptionProvider = "codex",
    *,
    account: str = _ACCOUNT,
    observed_at: datetime = _NOW - timedelta(minutes=1),
    window: SubscriptionWindow = _CODEX,
    node: str = "air",
) -> SubscriptionBalance:
    return SubscriptionBalance(
        node=node,
        provider=provider,
        account=account,
        observed_at=observed_at,
        expires_at=observed_at + timedelta(minutes=30),
        windows=(window,),
    )


def _reply(row: SubscriptionBalance) -> httpx.Response:
    snap = PeerBalances(
        node=row.node,
        observed_at=max(_NOW, row.observed_at or _NOW),
        entries=(row,),
        unavailable_hosts=(),
    )
    return httpx.Response(200, content=snap.model_dump_json())


@pytest.mark.parametrize(("provider", "window"), (("codex", _CODEX), ("antigravity", _AGY)))
async def test_background_probe_accepts_only_preferred_host_proof(
    provider: SubscriptionProvider, window: SubscriptionWindow
) -> None:
    requested: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.host)
        assert request.url.path == HOST_BALANCES_PEER_PATH
        assert request.content == b"{}"
        assert request.headers["Authorization"] == f"Bearer {_BEARER}"
        return _reply(_reading(provider, window=window))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        assert await _peer(client).should_skip_probe(provider, _ACCOUNT)
        assert not await _peer(client, "air").should_skip_probe(provider, _ACCOUNT)
        assert not await _peer(client).should_skip_probe("claude", _ACCOUNT)
    assert requested == ["air"]


@pytest.mark.parametrize(
    "row",
    (
        _reading(account="different"),
        _reading("antigravity", window=_AGY),
        _reading(observed_at=_NOW - timedelta(minutes=5)),
        _reading(observed_at=_NOW + timedelta(seconds=1)),
        _reading().model_copy(update={"expires_at": _NOW}),
        _reading(window=SubscriptionWindow(name="primary", remaining_percent=0, resets_at=_NOW)),
        _reading(node="zulu"),
        SubscriptionBalance(node="air", provider="codex", account=_ACCOUNT),
    ),
    ids=("account", "provider", "age", "future", "expiry", "reset", "node", "empty"),
)
async def test_background_probe_proceeds_without_qualifying_proof(row: SubscriptionBalance) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: _reply(row))) as client:
        assert not await _peer(client).should_skip_probe("codex", _ACCOUNT)


async def test_background_probe_proceeds_when_preferred_host_times_out() -> None:
    async def stalled(_request: httpx.Request) -> httpx.Response:
        _ = await asyncio.Event().wait()
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(stalled)) as client:
        async with asyncio.timeout(PULL_TIMEOUT_S + 1):
            assert not await _peer(client).should_skip_probe("codex", _ACCOUNT)


async def test_antigravity_resumes_local_probe_when_preferred_peer_reading_ages(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    marker = home / "agy-ran"
    executable = home / "agy"
    payload = {
        "status": "SUCCESS",
        "num_turns": 0,
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [{"window": "5h", "remaining_fraction": 0.75}],
                    }
                ]
            },
        },
    }
    _ = executable.write_text(
        f"#!/bin/sh\n: > {quote(str(marker))}\nprintf '%s\\n' {quote(json.dumps(payload))}\n",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    storage = prepare_host_balances(home, "mini", darwin=False)
    balances = LocalSubscriptionBalances(
        "mini",
        {"antigravity": _ACCOUNT},
        lambda: _NOW,
        storage.local_host_balances,
        storage.persist_balance,
        storage.discard_prior_accounts,
        antigravity=(executable, home),
    )
    observed_at = _NOW - timedelta(minutes=1)

    def transport(_request: httpx.Request) -> httpx.Response:
        return _reply(_reading("antigravity", window=_AGY, observed_at=observed_at))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        should_skip = _peer(client).should_skip_probe
        assert not await balances.refresh_antigravity_once(should_skip)
        assert not marker.exists()
        assert storage.local_host_balances() == ()

        observed_at -= timedelta(minutes=5)
        assert await balances.refresh_antigravity_once(should_skip)
    assert marker.exists()
    [reading] = storage.local_host_balances()
    assert (reading.node, reading.account, reading.observed_at) == ("mini", _ACCOUNT, _NOW)
    assert reading.windows == (
        _AGY.model_copy(update={"remaining_percent": 75, "duration_minutes": 300}),
    )
