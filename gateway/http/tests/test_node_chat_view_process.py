from collections.abc import Callable
from functools import partial
from pathlib import Path

import httpx
from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import AGENT
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    configure_node,
    get_when,
    operator_key,
    serve_fixture,
    start_gateway,
    start_owner,
)
from gateway.http.tests.node_operator_fixture import configure_operator_relay, operator_grant

_AGENT_ROUTE = f"/api/node/agents/{AGENT}"
_LIVE_AGENTS = "/api/node/chat/live/agents"
_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])


def _timeline(response: httpx.Response) -> list[dict[str, JsonValue]]:
    assert response.status_code == 200
    return _ROWS.validate_python(_VALUES.validate_json(response.content)["entries"])


async def _scoped_send(client: httpx.AsyncClient, key: str, content: str) -> httpx.Response:
    return await client.post(
        f"{_AGENT_ROUTE}/inbox",
        params={"generation": 0},
        json={"operation_key": key, "content": content},
    )


async def _write_chat_view(
    client: httpx.AsyncClient, action: str, key: str, **fields: JsonValue
) -> dict[str, JsonValue]:
    result = await client.post(
        f"{_AGENT_ROUTE}/view",
        params={"generation": 0},
        json={"action": action, "operation_key": operator_key(key), **fields},
    )
    assert result.status_code == 200, result.text
    return _VALUES.validate_python(_VALUES.validate_json(result.content)["chat_view"])


async def _operator_chat_view(client: httpx.AsyncClient) -> dict[str, JsonValue]:
    response = await client.get(_LIVE_AGENTS)
    assert response.status_code == 200, response.text
    (row,) = _ROWS.validate_python(_VALUES.validate_json(response.content)["agents"])
    return _VALUES.validate_python(row["chat_view"])


def _chat_gateway_client(port: int) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        trust_env=False,
    )


async def _exercise_chat_view(
    local: httpx.AsyncClient, remote: httpx.AsyncClient
) -> dict[str, JsonValue]:
    hidden = await _write_chat_view(remote, "set_chat_visibility", "hide", hidden=True)
    assert hidden["hidden"] is True
    assert (await _operator_chat_view(local))["hidden"] is True
    assert (
        await _scoped_send(local, operator_key("work-while-hidden"), "hello")
    ).status_code == 200
    timeline = await get_when(
        local,
        f"{_AGENT_ROUTE}/timeline?generation=0",
        lambda response: any(row["status"] == "completed" for row in _timeline(response)),
    )
    (latest,) = _timeline(timeline)
    position = latest["publication_id_decimal"]
    assert isinstance(position, str)
    assert (await _operator_chat_view(remote))["unread"] is True
    seen = await _write_chat_view(local, "advance_chat_seen", "read", up_to_id=position)
    assert seen["seen_id"] == position
    assert (await _operator_chat_view(remote))["unread"] is False
    marked = await _write_chat_view(remote, "mark_chat_unread", "manual")
    assert marked["unread"] is True
    assert (await _operator_chat_view(local)) == marked
    return marked


async def _assert_chat_view_after_restart(
    local: httpx.AsyncClient, remote: httpx.AsyncClient, marked: dict[str, JsonValue]
) -> None:
    assert await _operator_chat_view(remote) == marked
    restored = await _write_chat_view(local, "set_chat_visibility", "unhide", hidden=False)
    assert restored["hidden"] is False
    replay = await _write_chat_view(remote, "set_chat_visibility", "hide", hidden=True)
    assert replay["hidden"] is False
    revision = marked["manual_unread_revision"]
    assert isinstance(revision, str)
    cleared = await _write_chat_view(
        remote, "clear_chat_unread", "clear", observed_revision=revision
    )
    assert cleared["unread"] is False
    assert (await _operator_chat_view(local)) == cleared


async def test_chat_view_preferences_use_the_current_owner_and_survive_restart(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "ingress", tmp_path.resolve() / "owner"
    source.mkdir()
    target.mkdir()
    source_port, target_port, source_peer, target_peer, source_gateway, target_gateway = (
        unused_tcp_port_factory() for _ in range(6)
    )
    actions = [
        "timeline",
        "send",
        "set_chat_visibility",
        "advance_chat_seen",
        "mark_chat_unread",
        "clear_chat_unread",
    ]
    origin, owner = configure_operator_relay(
        source,
        target,
        source_port,
        target_port,
        source_peer,
        target_peer,
        target_peer,
        actions=actions,
    )
    config = _VALUES.validate_json(owner.read_bytes())
    config["operator_peer_grants"] = [
        operator_grant("air", actions),
        operator_grant("mini", actions),
    ]
    _ = owner.write_bytes(_VALUES.dump_json(config))
    receiver = partial(start_owner, target, owner)
    async with (
        serve_fixture(
            source, "gateway.log", partial(start_gateway, source, source_gateway, source_port)
        ),
        serve_fixture(
            target, "gateway.log", partial(start_gateway, target, target_gateway, target_port)
        ),
        serve_fixture(source, "owner.log", partial(start_owner, source, origin)),
        _chat_gateway_client(source_gateway) as remote,
        _chat_gateway_client(target_gateway) as local,
    ):
        async with serve_fixture(target, "owner.log", receiver):
            for client in (local, remote):
                _ = await get_when(
                    client, "/api/node/agents", lambda response: response.status_code == 200
                )
            marked = await _exercise_chat_view(local, remote)

        async with serve_fixture(target, "restarted.log", receiver):
            for client in (local, remote):
                _ = await get_when(
                    client, "/api/node/agents", lambda response: response.status_code == 200
                )
            await _assert_chat_view_after_restart(local, remote, marked)


async def test_timeline_grant_cannot_change_chat_view(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, owner_port)
    data = _VALUES.validate_json(config.read_bytes())
    data["operator_peer_grants"] = [operator_grant("mini", ["timeline"])]
    _ = config.write_bytes(_VALUES.dump_json(data))
    async with (
        serve_fixture(home, "owner.log", partial(start_owner, home, config)),
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        _chat_gateway_client(gateway_port) as client,
    ):
        _ = await get_when(client, _LIVE_AGENTS, lambda response: response.status_code == 200)
        for action, fields in (
            ("set_chat_visibility", {"hidden": True}),
            ("advance_chat_seen", {"up_to_id": "1"}),
            ("mark_chat_unread", {}),
            ("clear_chat_unread", {"observed_revision": "1"}),
        ):
            reply = await client.post(
                f"{_AGENT_ROUTE}/view",
                params={"generation": 0},
                json={"action": action, "operation_key": operator_key(action), **fields},
            )
            assert reply.status_code == 404
