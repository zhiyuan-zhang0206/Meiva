from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import httpx
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.host.status import (
    LiveHostUsage,
    LiveSubscriptionBalances,
    SubscriptionBalance,
    SubscriptionWindow,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    prepare_host_balances,
)
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    configure_node,
    get_when,
    lease_fixture_ports,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
)

_PARAMETERS: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_STATUS_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])


def _host_profile(
    home: Path, node: str, host_port: int, peer_port: int, endpoints: dict[str, str]
) -> Path:
    config = configure_node(home, host_port)
    data = read_node_document(home, config)
    data["node"] = node
    data["agents"] = []
    data["peer"] = {
        "host": "127.0.0.1",
        "port": peer_port,
        "endpoints": dict[str, JsonValue](endpoints),
    }
    save_node_config(home, config, data)
    return config


def _states(response: httpx.Response) -> dict[str, object]:
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result = _PARAMETERS.validate_json(response.content)
    assert result["scope"] == "live_node_hosts"
    rows = _STATUS_ROWS.validate_python(result["nodes"])
    assert all(row["agent_count"] is None and row["up_since_at"] is None for row in rows)
    return {str(row["node"]): row["state"] for row in rows}


async def test_node_status_reads_the_live_fleet_without_archive_or_agents(tmp_path: Path) -> None:
    local, remote = tmp_path.resolve() / "local", tmp_path.resolve() / "remote"
    local.mkdir()
    remote.mkdir()
    host_port, host_peer, remote_port, remote_peer, gateway_port = lease_fixture_ports(5)
    local_config = _host_profile(
        local, "mini", host_port, host_peer, {"air": f"http://127.0.0.1:{remote_peer}"}
    )
    remote_config = _host_profile(
        remote, "air", remote_port, remote_peer, {"mini": f"http://127.0.0.1:{host_peer}"}
    )
    route = "/api/status/live"
    async with (
        serve_fixture(
            local,
            "host.log",
            partial(start_host, local, local_config, browser_port=gateway_port),
        ),
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_port}", trust_env=False) as client,
    ):
        _ = await get_when(client, route, lambda r: r.status_code == 401)
        client.headers["Authorization"] = f"Bearer {HOST_TOKEN}"
        async with serve_fixture(remote, "host.log", partial(start_host, remote, remote_config)):
            response = await get_when(
                client,
                route,
                lambda r: r.status_code == 200 and _states(r).get("air") == "responding",
            )
            assert _states(response) == {
                "mini": "responding",
                "air": "responding",
            }
            wrong_auth = {"Authorization": "Bearer wrong-fixture-token-00000000000000000000"}
            refused = await client.post(
                f"http://127.0.0.1:{remote_peer}/host-local/status-peer",
                json={},
                headers=wrong_auth,
            )
            assert refused.status_code == 401
            peer_ok = await client.post(
                f"http://127.0.0.1:{remote_peer}/host-local/status-peer", json={}
            )
            assert peer_ok.status_code == 200
        assert _states(await client.get(route)) == {
            "mini": "responding",
            "air": "unavailable",
        }
        assert (await client.get(route + "?node=other")).status_code == 400
        assert (await client.post(route)).status_code == 405
        assert (await client.get("/api/chat/agents")).status_code == 404


def _quota_config(config: Path, **aliases: str) -> None:
    data = _PARAMETERS.validate_json(config.read_bytes())
    data["subscription_account_aliases"] = dict[str, JsonValue](aliases)
    _ = config.write_bytes(_PARAMETERS.dump_json(data))


def _balances_ready(response: httpx.Response) -> bool:
    return (
        response.status_code == 200
        and not LiveSubscriptionBalances.model_validate_json(response.content).unavailable_hosts
    )


def _assert_balances_payload(
    result: httpx.Response, codex: SubscriptionBalance, shared_claude: SubscriptionBalance
) -> None:
    assert result.headers["cache-control"] == "no-store"
    data = LiveSubscriptionBalances.model_validate_json(result.content)
    by_account = {row.account: row for row in data.entries}
    assert {(row.provider, row.account) for row in data.entries} == {
        ("codex", "one"),
        ("claude", "duplicate"),
        ("antigravity", "two"),
    }
    assert by_account["one"] == codex
    assert by_account["duplicate"] == shared_claude
    assert by_account["two"].node == "air"
    assert by_account["two"].windows == ()
    assert not data.unavailable_hosts


def _seed_shared_claude_balance(mini: Path, air: Path, observed: datetime) -> SubscriptionBalance:
    newer = SubscriptionBalance(
        node="air",
        provider="claude",
        account="duplicate",
        observed_at=observed,
        expires_at=observed + timedelta(minutes=30),
        windows=(SubscriptionWindow(name="session", remaining_percent=78),),
    )
    older = newer.model_copy(
        update={
            "node": "mini",
            "observed_at": observed - timedelta(minutes=1),
            "expires_at": observed + timedelta(minutes=29),
        }
    )
    assert prepare_host_balances(mini, "mini", darwin=False).persist_balance(older)
    assert prepare_host_balances(air, "air", darwin=False).persist_balance(newer)
    return newer


async def test_subscription_balances_follow_known_hosts_without_agent_history(
    tmp_path: Path,
) -> None:
    mini, air = tmp_path.resolve() / "mini", tmp_path.resolve() / "air"
    mini.mkdir()
    air.mkdir()
    mini_port, mini_peer, air_port, air_peer, mini_gateway, air_gateway = lease_fixture_ports(6)
    mc = _host_profile(mini, "mini", mini_port, mini_peer, {"air": f"http://127.0.0.1:{air_peer}"})
    ac = _host_profile(air, "air", air_port, air_peer, {"mini": f"http://127.0.0.1:{mini_peer}"})
    _quota_config(mc, codex="one", claude="duplicate")
    _quota_config(ac, antigravity="two", claude="duplicate")
    observed = datetime(2026, 12, 1, tzinfo=UTC)
    fixture = SubscriptionBalance(
        node="mini",
        provider="codex",
        account="one",
        observed_at=observed,
        expires_at=observed + timedelta(minutes=30),
        windows=(SubscriptionWindow(name="primary", remaining_percent=0),),
    )
    assert prepare_host_balances(mini, "mini", darwin=False).persist_balance(fixture)
    shared_claude = _seed_shared_claude_balance(mini, air, observed)
    route = "/api/status/balances"
    async with (
        serve_fixture(mini, "host.log", partial(start_host, mini, mc, browser_port=mini_gateway)),
        serve_fixture(air, "host.log", partial(start_host, air, ac, browser_port=air_gateway)),
        httpx.AsyncClient(trust_env=False) as client,
    ):
        urls = tuple(f"http://127.0.0.1:{port}{route}" for port in (mini_gateway, air_gateway))
        for url in urls:
            _ = await get_when(client, url, lambda r: r.status_code == 401)
        client.headers["Authorization"] = f"Bearer {HOST_TOKEN}"
        for url in urls:
            result = await get_when(client, url, _balances_ready)
            _assert_balances_payload(result, fixture, shared_claude)
            assert (await client.get(url + "?node=air")).status_code == 400
        wrong_auth = {"Authorization": "Bearer wrong-fixture-token-00000000000000000000"}
        refused = await client.post(
            f"http://127.0.0.1:{air_peer}/host-local/balances-peer",
            json={},
            headers=wrong_auth,
        )
        assert refused.status_code == 401
        peer_ok = await client.post(
            f"http://127.0.0.1:{air_peer}/host-local/balances-peer", json={}
        )
        assert peer_ok.status_code == 200


async def test_cluster_usage_and_balances_follow_current_hosts(tmp_path: Path) -> None:
    mini, air = tmp_path.resolve() / "mini", tmp_path.resolve() / "air"
    mini.mkdir()
    air.mkdir()
    mini_port, mini_peer, air_port, air_peer, air_gateway = lease_fixture_ports(5)
    mc = _host_profile(mini, "mini", mini_port, mini_peer, {"air": f"http://127.0.0.1:{air_peer}"})
    ac = _host_profile(air, "air", air_port, air_peer, {"mini": f"http://127.0.0.1:{mini_peer}"})
    _quota_config(mc, antigravity="mini-account")
    _quota_config(ac, antigravity="air-account")

    async with (
        serve_fixture(air, "host.log", partial(start_host, air, ac, browser_port=air_gateway)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{air_gateway}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
        ) as client,
    ):
        probe = await get_when(client, "/api/status/usage?hours=1", lambda r: r.status_code == 200)
        now = LiveHostUsage.model_validate_json(probe.content).as_of
        assert LiveHostUsage.model_validate_json(probe.content).unavailable_hosts == ("mini",)

        reading = SubscriptionBalance(
            node="mini",
            provider="antigravity",
            account="mini-account",
            observed_at=now - timedelta(hours=1),
            expires_at=now - timedelta(minutes=30),
            windows=(SubscriptionWindow(group="gemini", name="session", remaining_percent=62.5),),
        )
        assert prepare_host_balances(mini, "mini", darwin=False).persist_balance(reading)

        async with serve_fixture(mini, "host.log", partial(start_host, mini, mc)):
            usage_reply = await get_when(
                client,
                "/api/status/usage?hours=1",
                lambda r: (
                    r.status_code == 200
                    and not LiveHostUsage.model_validate_json(r.content).unavailable_hosts
                ),
            )
            usage = LiveHostUsage.model_validate_json(usage_reply.content)
            assert usage.tokens is None

            bal_reply = await get_when(
                client,
                "/api/status/balances",
                lambda r: (
                    r.status_code == 200
                    and not LiveSubscriptionBalances.model_validate_json(
                        r.content
                    ).unavailable_hosts
                ),
            )
            balances = LiveSubscriptionBalances.model_validate_json(bal_reply.content)
            by_account = {entry.account: entry for entry in balances.entries}
            assert set(by_account) == {"air-account", "mini-account"}
            assert by_account["mini-account"] == reading
            assert by_account["air-account"].node == "air"
            assert by_account["air-account"].windows == ()


async def test_attention_focus_is_pulled_into_peer_live_usage(tmp_path: Path) -> None:
    mini, air = tmp_path.resolve() / "mini", tmp_path.resolve() / "air"
    mini.mkdir()
    air.mkdir()
    mini_port, mini_peer, air_port, air_peer, mini_gateway, air_gateway = lease_fixture_ports(6)
    mc = _host_profile(mini, "mini", mini_port, mini_peer, {"air": f"http://127.0.0.1:{air_peer}"})
    ac = _host_profile(air, "air", air_port, air_peer, {"mini": f"http://127.0.0.1:{mini_peer}"})

    async with (
        serve_fixture(mini, "host.log", partial(start_host, mini, mc, browser_port=mini_gateway)),
        serve_fixture(air, "host.log", partial(start_host, air, ac, browser_port=air_gateway)),
        httpx.AsyncClient(trust_env=False) as client,
    ):
        mini_focus = f"http://127.0.0.1:{mini_gateway}/api/attention/focus"
        unauth = await get_when(
            client,
            f"http://127.0.0.1:{mini_gateway}/api/status/live",
            lambda r: r.status_code == 401,
        )
        assert unauth.status_code == 401
        assert (
            await client.post(
                mini_focus,
                json={"client_id": "tab-1", "agent_uuid": "0190a000-0000-7000-8000-000000000010"},
            )
        ).status_code == 401

        client.headers["Authorization"] = f"Bearer {HOST_TOKEN}"
        _ = await get_when(
            client,
            f"http://127.0.0.1:{mini_gateway}/api/status/usage?hours=1",
            lambda r: r.status_code == 200,
        )
        _ = await get_when(
            client,
            f"http://127.0.0.1:{air_gateway}/api/status/usage?hours=1",
            lambda r: r.status_code == 200,
        )
        first = await client.post(
            mini_focus,
            json={"client_id": "tab-1", "agent_uuid": "0190a000-0000-7000-8000-000000000010"},
        )
        assert first.status_code == 202
        second = await client.post(
            mini_focus,
            json={"client_id": "tab-1", "agent_uuid": "0190a000-0000-7000-8000-000000000020"},
        )
        assert second.status_code == 202

        def _has_synced_attention(response: httpx.Response) -> bool:
            if response.status_code != 200:
                return False
            parsed = LiveHostUsage.model_validate_json(response.content)
            return (
                parsed.attention is not None
                and parsed.attention.looks >= 2
                and parsed.attention.switches >= 1
            )

        air_usage = await get_when(
            client,
            f"http://127.0.0.1:{air_gateway}/api/status/usage?hours=1",
            _has_synced_attention,
        )
        parsed = LiveHostUsage.model_validate_json(air_usage.content)
        assert parsed.attention is not None
        assert parsed.attention.switches == 1
        assert parsed.attention.looks == 2
        assert parsed.attention.quiet_seconds is not None and parsed.attention.quiet_seconds >= 0
