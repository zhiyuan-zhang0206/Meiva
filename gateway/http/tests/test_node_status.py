from collections.abc import Callable
from functools import partial
from pathlib import Path

import httpx
from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import KEYS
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
    data["peer"] = {
        "host": "127.0.0.1",
        "port": peer_port,
        "node_key_file": str(key),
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
                "mba": "unverified",
            }
            refused = await client.post(
                f"http://127.0.0.1:{remote_peer}/owner-local/status-peer", json={}
            )
            assert refused.status_code == 403
        assert _states(await client.get(route)) == {
            "mini": "responding",
            "air": "unavailable",
            "mba": "unverified",
        }
        assert (await client.get(route + "?node=other")).status_code == 400
        assert (await client.post(route)).status_code == 405
        assert (await client.get("/api/node/chat/agents")).status_code == 404
