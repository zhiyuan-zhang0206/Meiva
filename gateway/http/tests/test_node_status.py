from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import httpx
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.status import (
    LiveSubscriptionBalances,
    SubscriptionBalance,
    SubscriptionWindow,
)
from base.cluster.authority.peer_contract.tests.signing import KEYS
from base.host.private_storage import write_private_bytes
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    configure_node,
    get_when,
    serve_fixture,
    start_gateway,
    start_owner,
)

_PARAMETERS: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_STATUS_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])


def _owner_profile(
    home: Path, node: str, owner_port: int, peer_port: int, endpoints: dict[str, str]
) -> Path:
    config = configure_node(home, owner_port)
    data = _PARAMETERS.validate_json(config.read_bytes())
    data["node"] = node
    data["agents"] = []
    key = home / "node-signing-key"
    _ = key.write_text(KEYS[node].private_bytes_raw().hex())
    key.chmod(0o600)
    token_file = home / "cluster-token"
    _ = token_file.write_text("cluster-peer-token-fixture-0123456789abcdef")
    token_file.chmod(0o600)
    data["peer"] = {
        "host": "127.0.0.1",
        "port": peer_port,
        "node_key_file": str(key),
        "cluster_token_file": str(token_file),
        "endpoints": dict[str, JsonValue](endpoints),
    }
    _ = config.write_bytes(_PARAMETERS.dump_json(data))
    return config


def _states(response: httpx.Response) -> dict[str, object]:
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result = _PARAMETERS.validate_json(response.content)
    assert result["scope"] == "live_node_owners"
    rows = _STATUS_ROWS.validate_python(result["nodes"])
    assert all(row["agent_count"] is None and row["up_since_at"] is None for row in rows)
    return {str(row["node"]): row["state"] for row in rows}


async def test_node_status_reads_the_live_fleet_without_archive_or_agents(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    local, remote = tmp_path.resolve() / "local", tmp_path.resolve() / "remote"
    local.mkdir()
    remote.mkdir()
    owner_port, owner_peer, remote_port, remote_peer, gateway_port = (
        unused_tcp_port_factory() for _ in range(5)
    )
    local_config = _owner_profile(
        local, "mini", owner_port, owner_peer, {"air": f"http://127.0.0.1:{remote_peer}"}
    )
    remote_config = _owner_profile(remote, "air", remote_port, remote_peer, {})
    route = "/api/node/status/live"
    async with (
        serve_fixture(local, "owner.log", partial(start_owner, local, local_config)),
        serve_fixture(
            local, "gateway.log", partial(start_gateway, local, gateway_port, owner_port)
        ),
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_port}", trust_env=False) as client,
    ):
        _ = await get_when(client, route, lambda r: r.status_code == 401)
        client.headers["Authorization"] = f"Bearer {GATEWAY_TOKEN}"
        async with serve_fixture(remote, "owner.log", partial(start_owner, remote, remote_config)):
            response = await get_when(
                client,
                route,
                lambda r: r.status_code == 200 and _states(r).get("air") == "responding",
            )
            assert _states(response) == {
                "mini": "responding",
                "air": "responding",
                "laptop-air": "unverified",
            }
            refused = await client.post(
                f"http://127.0.0.1:{remote_peer}/owner-local/status-peer", json={}
            )
            assert refused.status_code == 401
        assert _states(await client.get(route)) == {
            "mini": "responding",
            "air": "unavailable",
            "laptop-air": "unverified",
        }
        assert (await client.get(route + "?node=other")).status_code == 400
        assert (await client.post(route)).status_code == 405
        assert (await client.get("/api/node/chat/agents")).status_code == 404


def _quota_config(config: Path, entries: tuple[tuple[str, str], ...]) -> None:
    data = _PARAMETERS.validate_json(config.read_bytes())
    data["subscription_balances"] = [
        {"account": account, "provider": provider} for account, provider in entries
    ]
    _ = config.write_bytes(_PARAMETERS.dump_json(data))


def _balances_ready(response: httpx.Response) -> bool:
    if response.status_code != 200:
        return False
    parsed = LiveSubscriptionBalances.model_validate_json(response.content)
    return len(parsed.entries) == 4 and "laptop-air" in parsed.unavailable_nodes


def _assert_balances_payload(result: httpx.Response, fixture: SubscriptionBalance) -> None:
    assert result.headers["cache-control"] == "no-store"
    data = LiveSubscriptionBalances.model_validate_json(result.content)
    by_account = {row.account: row for row in data.entries}
    assert {(row.provider, row.account) for row in data.entries} == {
        ("codex", "one"),
        ("claude", "duplicate"),
        ("antigravity", "two"),
        ("claude", "three"),
    }
    assert by_account["one"] == fixture
    assert by_account["two"].node == "air"
    assert by_account["three"].node == "air"
    assert by_account["duplicate"].node in {"mini", "air"}
    assert all(not row.windows for row in data.entries if row.account != "one")
    assert set(data.unavailable_nodes) == {"laptop-air"}


async def test_subscription_balances_follow_signed_owners_without_agent_history(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    mini, air = tmp_path.resolve() / "mini", tmp_path.resolve() / "air"
    mini.mkdir()
    air.mkdir()
    mini_port, mini_peer, air_port, air_peer, mini_gateway, air_gateway = (
        unused_tcp_port_factory() for _ in range(6)
    )
    mc = _owner_profile(mini, "mini", mini_port, mini_peer, {"air": f"http://127.0.0.1:{air_peer}"})
    ac = _owner_profile(air, "air", air_port, air_peer, {"mini": f"http://127.0.0.1:{mini_peer}"})
    _quota_config(mc, (("one", "codex"), ("duplicate", "claude")))
    _quota_config(ac, (("two", "antigravity"), ("duplicate", "claude"), ("three", "claude")))
    observed = datetime(2026, 12, 1, tzinfo=UTC)
    fixture = SubscriptionBalance(
        node="mini",
        provider="codex",
        account="one",
        observed_at=observed,
        expires_at=observed + timedelta(minutes=30),
        windows=(SubscriptionWindow(name="primary", remaining_percent=0),),
    )
    write_private_bytes(
        mini / "subscription-balances" / "codex-one.json", fixture.model_dump_json().encode()
    )
    wrong_owner = fixture.model_copy(update={"provider": "antigravity", "account": "two"})
    write_private_bytes(
        air / "subscription-balances" / "antigravity-two.json",
        wrong_owner.model_dump_json().encode(),
    )
    route = "/api/node/status/balances"
    async with (
        serve_fixture(mini, "owner.log", partial(start_owner, mini, mc)),
        serve_fixture(air, "owner.log", partial(start_owner, air, ac)),
        serve_fixture(mini, "gateway.log", partial(start_gateway, mini, mini_gateway, mini_port)),
        serve_fixture(air, "gateway.log", partial(start_gateway, air, air_gateway, air_port)),
        httpx.AsyncClient(trust_env=False) as client,
    ):
        urls = tuple(f"http://127.0.0.1:{port}{route}" for port in (mini_gateway, air_gateway))
        for url in urls:
            _ = await get_when(client, url, lambda r: r.status_code == 401)
        client.headers["Authorization"] = f"Bearer {GATEWAY_TOKEN}"
        for url in urls:
            result = await get_when(client, url, _balances_ready)
            _assert_balances_payload(result, fixture)
            assert (await client.get(url + "?node=air")).status_code == 400
        refused = await client.post(
            f"http://127.0.0.1:{air_peer}/owner-local/balances-peer", json={}
        )
        assert refused.status_code == 401
