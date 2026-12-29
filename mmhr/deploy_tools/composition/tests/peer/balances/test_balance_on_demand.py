"""Balances are read when a page asks: by any Host logged into the account, and only then."""

import asyncio
import base64
import json
import stat
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from base.api_contracts.host.transport.status import (
    BalanceRateLimitedError,
    SubscriptionBalance,
    SubscriptionProvider,
    SubscriptionWindow,
    subscription_account_key,
)
from mmhr.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
)
from mmhr.agent_host.invocation.host_runtime.user_views.host_status import (
    BalanceOffer,
    HostStatusService,
    LocalBalanceRefresher,
    PeerBalances,
)
from mmhr.fleet.agents.agent_message_http import AgentMessagePeerExchange
from mmhr.fleet.host_status import HostStatusPeer

_NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
_OFFER = BalanceOffer(provider="codex", account="id-shared")


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_a_host_that_cannot_be_reached_hands_the_probe_to_the_next(tmp_path: Path) -> None:
    probes: list[str] = []
    holders = frozenset({"one", "two"})

    def handle(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if request.url.path.endswith("refresh-peer"):
            probes.append(host)
            if len(probes) == 1:
                raise httpx.ConnectError("unreachable", request=request)
            return httpx.Response(200, json={})
        reply = PeerBalances(
            node=host, observed_at=_NOW, entries=(), offers=(_OFFER,), unavailable_hosts=()
        )
        return httpx.Response(200, content=reply.model_dump_json())

    exchange = AgentMessagePeerExchange(
        lambda host: httpx.URL(f"http://{host}"), transport=httpx.MockTransport(handle)
    )
    peer = HostStatusPeer("here", holders, exchange, lambda: _NOW)
    status = HostStatusService("here", holders, lambda: _NOW, peer)
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(status.run(stop))
        assert (await status.read_balances())[0] == 200
        await _until(lambda: len(probes) == 2)
        stop.set()

    assert sorted(probes) == ["one", "two"]


def _recording_refresh(calls: list[SubscriptionProvider]) -> LocalBalanceRefresher:
    async def refresh(provider: SubscriptionProvider, *, force: bool = False) -> bool:
        del force
        calls.append(provider)
        return True

    return refresh


async def test_nothing_is_probed_while_no_page_is_read() -> None:
    calls: list[SubscriptionProvider] = []
    exchange = AgentMessagePeerExchange(lambda _host: httpx.URL("http://peer"))
    peer = HostStatusPeer(
        "here",
        frozenset(),
        exchange,
        lambda: _NOW,
        local_offers=lambda: (_OFFER,),
        local_refresh=_recording_refresh(calls),
    )
    status = HostStatusService(
        "here",
        frozenset({"here"}),
        lambda: _NOW,
        peer,
        local_offers=lambda: (_OFFER,),
        local_refresh=_recording_refresh(calls),
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(status.run(stop))
        # Another Host listing this one's accounts is not a probe either.
        assert (await peer.receive_balances(b"{}"))[0] == 200
        await asyncio.sleep(0.05)
        stop.set()

    assert calls == []


async def test_one_account_is_probed_once_while_a_probe_is_in_flight() -> None:
    calls: list[SubscriptionProvider] = []
    release = asyncio.Event()

    async def refresh(provider: SubscriptionProvider, *, force: bool = False) -> bool:
        del force
        calls.append(provider)
        _ = await release.wait()
        return True

    status = HostStatusService(
        "here",
        frozenset({"here"}),
        lambda: _NOW,
        None,
        local_offers=lambda: (_OFFER,),
        local_refresh=refresh,
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(status.run(stop))
        assert (await status.read_balances())[0] == 200
        await _until(lambda: bool(calls))
        assert (await status.read_balances())[0] == 200
        await asyncio.sleep(0.05)
        release.set()
        stop.set()

    assert calls == ["codex"]


def _codex_reading(
    node: str, observed_at: datetime, account: str = "id-shared"
) -> SubscriptionBalance:
    return SubscriptionBalance(
        node=node,
        provider="codex",
        account=account,
        observed_at=observed_at,
        expires_at=observed_at + timedelta(minutes=30),
        windows=(SubscriptionWindow(name="primary", duration_minutes=300, remaining_percent=80.0),),
    )


def _codex_auth_file(user_home: Path, *, user_id: str, email: str) -> None:
    codex_dir = user_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload_bytes = json.dumps(
        {
            "email": email,
            "https://api.openai.com/auth": {"chatgpt_user_id": user_id},
        }
    ).encode()
    payload = base64.urlsafe_b64encode(payload_bytes).decode().rstrip("=")
    _ = (codex_dir / "auth.json").write_text(
        json.dumps({"tokens": {"id_token": f"{header}.{payload}.sig"}}), encoding="utf-8"
    )


async def test_reads_within_30_minutes_trigger_zero_external_probes() -> None:
    now = _NOW
    calls: list[SubscriptionProvider] = []
    cached = _codex_reading("here", now - timedelta(minutes=2))
    status = HostStatusService(
        "here",
        frozenset({"here"}),
        lambda: now,
        None,
        local_balances=lambda: (cached,),
        local_offers=lambda: (_OFFER,),
        local_refresh=_recording_refresh(calls),
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(status.run(stop))
        for _ in range(10):
            assert (await status.read_balances())[0] == 200
            now += timedelta(minutes=1)
        await asyncio.sleep(0.05)
        stop.set()

    assert calls == []


async def test_concurrent_cold_reads_singleflight_to_one_probe() -> None:
    calls: list[SubscriptionProvider] = []
    release = asyncio.Event()

    async def refresh(provider: SubscriptionProvider, *, force: bool = False) -> bool:
        del force
        calls.append(provider)
        _ = await release.wait()
        return True

    status = HostStatusService(
        "here",
        frozenset({"here"}),
        lambda: _NOW,
        None,
        local_offers=lambda: (_OFFER,),
        local_refresh=refresh,
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(status.run(stop))
        results = await asyncio.gather(*(status.read_balances() for _ in range(6)))
        assert all(code == 200 for code, _, _ in results)
        await _until(lambda: bool(calls))
        await asyncio.sleep(0.05)
        release.set()
        stop.set()

    assert calls == ["codex"]


async def test_upstream_429_stops_4_host_cascade_and_cools_down_account() -> None:
    now = _NOW
    probes: list[str] = []
    holders = frozenset({"host-a", "host-b", "host-c", "host-d"})

    def handle(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if request.url.path.endswith("refresh-peer"):
            probes.append(host)
            return httpx.Response(429, json={"error": "rate limited"})
        reply = PeerBalances(
            node=host, observed_at=now, entries=(), offers=(_OFFER,), unavailable_hosts=()
        )
        return httpx.Response(200, content=reply.model_dump_json())

    exchange = AgentMessagePeerExchange(
        lambda host: httpx.URL(f"http://{host}"), transport=httpx.MockTransport(handle)
    )
    peer = HostStatusPeer("here", holders, exchange, lambda: now)
    status = HostStatusService("here", holders, lambda: now, peer)
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(status.run(stop))
        assert (await status.read_balances())[0] == 200
        await _until(lambda: len(probes) == 1)
        await asyncio.sleep(0.05)
        assert len(probes) == 1
        # Cooldown blocks both automatic reads and explicit manual refresh.
        for _ in range(3):
            now += timedelta(seconds=30)
            assert (await status.read_balances())[0] == 200
            assert (await status.refresh_balances())[0] == 200
        await asyncio.sleep(0.05)
        assert len(probes) == 1
        stop.set()


async def test_receive_refresh_returns_429_on_rate_limit_and_503_on_unavailable() -> None:
    exchange = AgentMessagePeerExchange(lambda _host: httpx.URL("http://peer"))

    async def limited(provider: SubscriptionProvider, *, force: bool = False) -> bool:
        del provider, force
        raise BalanceRateLimitedError("rate limited")

    async def unavailable(provider: SubscriptionProvider, *, force: bool = False) -> bool:
        del provider, force
        return False

    limited_peer = HostStatusPeer(
        "here", frozenset(), exchange, lambda: _NOW, local_refresh=limited
    )
    unavailable_peer = HostStatusPeer(
        "here", frozenset(), exchange, lambda: _NOW, local_refresh=unavailable
    )
    assert (await limited_peer.receive_refresh(b'{"provider":"codex"}'))[0] == 429
    assert (await unavailable_peer.receive_refresh(b'{"provider":"codex"}'))[0] == 503


async def test_claude_idle_host_refreshes_usage_once_and_cools_down_unknown_login(
    tmp_path: Path,
) -> None:
    now = _NOW
    account = subscription_account_key("claude@example.com", kind="email")
    stale_reading = SubscriptionBalance(
        node="host-a",
        provider="claude",
        account=account,
        observed_at=now - timedelta(minutes=45),
        expires_at=now - timedelta(minutes=15),
        windows=(SubscriptionWindow(name="session", duration_minutes=300, remaining_percent=70.0),),
    )
    readings = [stale_reading]

    def persist(reading: SubscriptionBalance) -> bool:
        readings[:] = [reading]
        return True

    calls_file = tmp_path / "claude-calls"
    status_file = tmp_path / "claude-status.json"
    _ = status_file.write_text(
        json.dumps(
            {
                "loggedIn": True,
                "authMethod": "claude.ai",
                "email": "claude@example.com",
            }
        ),
        encoding="utf-8",
    )
    usage_file = tmp_path / "claude-usage.json"
    _ = usage_file.write_text(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 0,
                "result": "Current session: 24% used",
            }
        ),
        encoding="utf-8",
    )
    claude_bin = tmp_path / "claude"
    _ = claude_bin.write_text(
        (
            f"#!/bin/sh\nprintf '%s\\n' \"$1\" >> '{calls_file}'\n"
            f"if [ \"$1\" = auth ]; then cat '{status_file}'; else cat '{usage_file}'; fi\n"
        ),
        encoding="utf-8",
    )
    claude_bin.chmod(stat.S_IRWXU)

    store = LocalSubscriptionBalances(
        node="host-a",
        aliases={},
        clock=lambda: now,
        read_stored=lambda: tuple(readings),
        persist=persist,
        discard_prior=lambda _provider, _account: None,
        claude=(claude_bin, tmp_path),
    )
    status = HostStatusService(
        "host-a",
        frozenset({"host-a"}),
        lambda: now,
        None,
        local_balances=store.read,
        local_offers=lambda: tuple(BalanceOffer(provider=p, account=a) for p, a in store.offers()),
        local_refresh=store.refresh_checked,
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(status.run(stop))
        assert (await status.read_balances())[0] == 200
        await _until(lambda: readings[0] != stale_reading)
        for _ in range(10):
            now += timedelta(minutes=1)
            assert (await status.read_balances())[0] == 200
        stop.set()
    assert calls_file.read_text(encoding="utf-8").splitlines() == ["auth", "-p"]
    assert readings[0].windows[0].remaining_percent == 76.0

    # Unknown login state must trigger the 5-minute provider cooldown.
    _ = status_file.write_text(json.dumps({"authMethod": "none"}), encoding="utf-8")
    now += timedelta(minutes=30)
    raised = False
    try:
        _ = await store.refresh_checked("claude")
    except BalanceRateLimitedError:
        raised = True
    assert raised
    assert calls_file.read_text(encoding="utf-8").splitlines() == ["auth", "-p", "auth"]
    now += timedelta(minutes=2)
    raised = False
    try:
        _ = await store.refresh_checked("claude")
    except BalanceRateLimitedError:
        raised = True
    assert raised
    assert calls_file.read_text(encoding="utf-8").splitlines() == ["auth", "-p", "auth"]


async def test_codex_refresh_short_circuits_before_spawning_process(tmp_path: Path) -> None:
    now = _NOW
    _codex_auth_file(tmp_path, user_id="user-1", email="user@example.com")
    account = subscription_account_key("user-1", kind="user")
    recent = _codex_reading("here", now - timedelta(minutes=5), account=account)
    calls_file = tmp_path / "codex-calls"
    codex_bin = tmp_path / "codex"
    _ = codex_bin.write_text(
        f"#!/bin/sh\necho x >> '{calls_file}'\nexit 1\n",
        encoding="utf-8",
    )
    codex_bin.chmod(stat.S_IRWXU)

    store = LocalSubscriptionBalances(
        node="here",
        aliases={},
        clock=lambda: now,
        read_stored=lambda: (recent,),
        persist=lambda _entry: True,
        discard_prior=lambda _provider, _account: None,
        codex=(codex_bin, tmp_path),
    )
    assert await store.refresh("codex")
    assert not calls_file.exists()


async def test_manual_refresh_bypasses_30m_cache_but_respects_60s_cooldown() -> None:
    now = _NOW
    calls: list[tuple[SubscriptionProvider, bool]] = []
    cached = _codex_reading("here", now - timedelta(minutes=10))

    async def refresh(provider: SubscriptionProvider, *, force: bool = False) -> bool:
        calls.append((provider, force))
        return True

    status = HostStatusService(
        "here",
        frozenset({"here"}),
        lambda: now,
        None,
        local_balances=lambda: (cached,),
        local_offers=lambda: (_OFFER,),
        local_refresh=refresh,
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(status.run(stop))
        # Auto read within 30 minutes does not probe.
        assert (await status.read_balances())[0] == 200
        await asyncio.sleep(0.03)
        assert calls == []

        # Five rapid manual refresh clicks trigger at most one probe.
        for _ in range(5):
            assert (await status.refresh_balances())[0] == 200
            await asyncio.sleep(0.02)
        assert calls == [("codex", True)]

        # After the 60s manual cooldown elapses, another explicit click may probe once more.
        now += timedelta(seconds=61)
        assert (await status.refresh_balances())[0] == 200
        await asyncio.sleep(0.03)
        stop.set()
    assert calls == [("codex", True), ("codex", True)]
