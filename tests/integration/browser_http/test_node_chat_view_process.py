from collections.abc import Callable
from functools import partial
from pathlib import Path

import httpx
from pydantic import JsonValue, TypeAdapter

from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_payload_visibility
from meiva_meta_harness.storage.schemas.turn_activity import USER_SENDS_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    agent_list_when,
    get_when,
    serve_fixture,
    start_host,
    user_key,
)
from tests.integration.browser_http.node_user_fixture import (
    configure_user_relay,
)

_AGENT_ROUTE = f"/api/agents/{AGENT}"
_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])


def _timeline(response: httpx.Response) -> list[dict[str, JsonValue]]:
    assert response.status_code == 200
    return _ROWS.validate_python(_VALUES.validate_json(response.content)["items"])


async def _scoped_send(client: httpx.AsyncClient, key: str, content: str) -> httpx.Response:
    return await client.post(
        f"{_AGENT_ROUTE}/inbox",
        json={"operation_key": key, "content": content},
    )


async def _write_chat_view(
    client: httpx.AsyncClient, action: str, **fields: JsonValue
) -> dict[str, JsonValue]:
    result = await client.post(
        f"{_AGENT_ROUTE}/view",
        json={"action": action, **fields},
    )
    assert result.status_code == 200, result.text
    return _VALUES.validate_python(_VALUES.validate_json(result.content)["chat_view"])


async def _user_chat_view(
    client: httpx.AsyncClient, ready: Callable[[dict[str, JsonValue]], bool]
) -> dict[str, JsonValue]:
    """The Agent's view as soon as the list, which follows every write, satisfies `ready`."""

    def view(response: httpx.Response) -> dict[str, JsonValue]:
        rows = _ROWS.validate_python(_VALUES.validate_json(response.content)["agents"])
        return _VALUES.validate_python(rows[0]["chat_view"]) if rows else {}

    return view(
        await agent_list_when(
            client, lambda reply: bool(view(reply)) and ready(view(reply)), hosts=2
        )
    )


def _chat_gateway_client(port: int) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        headers={"Authorization": f"Bearer {HOST_TOKEN}"},
        trust_env=False,
    )


async def _exercise_chat_view(
    local: httpx.AsyncClient, remote: httpx.AsyncClient
) -> dict[str, JsonValue]:
    hidden = await _write_chat_view(remote, "set_chat_visibility", hidden=True)
    assert hidden["hidden"] is True
    _ = await _user_chat_view(local, lambda view: view["hidden"] is True)
    key = user_key("work-while-hidden")
    first = await _scoped_send(remote, key, "hello")
    repeat = await _scoped_send(local, key, "hello")
    assert first.status_code == repeat.status_code == 200
    accepted = _VALUES.validate_json(first.content)
    replayed = _VALUES.validate_json(repeat.content)
    assert accepted["inserted"] is True and replayed["inserted"] is False
    assert accepted["inbox_id"] == replayed["inbox_id"]
    position = await _wait_for_latest_reply_seq(local)
    _ = await _user_chat_view(
        remote, lambda view: view["unread"] is True and view["hidden"] is False
    )
    seen = await _write_chat_view(local, "advance_chat_seen", up_to_seq=position)
    assert seen["seen_seq"] == position
    _ = await _user_chat_view(remote, lambda view: view["unread"] is False)
    marked = await _write_chat_view(remote, "mark_chat_unread")
    assert marked["unread"] is True
    _ = await _user_chat_view(local, lambda view: view == marked)
    return marked


async def _assert_chat_view_after_restart(
    local: httpx.AsyncClient, remote: httpx.AsyncClient, marked: dict[str, JsonValue]
) -> None:
    _ = await _user_chat_view(remote, lambda view: view == marked)
    restored = await _write_chat_view(local, "set_chat_visibility", hidden=False)
    assert restored["hidden"] is False
    replay = await _write_chat_view(remote, "set_chat_visibility", hidden=True)
    assert replay["hidden"] is True
    assert await _write_chat_view(local, "set_chat_visibility", hidden=True) == replay
    revision = marked["manual_unread_revision"]
    assert isinstance(revision, str)
    marked_again = await _write_chat_view(local, "mark_chat_unread")
    new_revision = marked_again["manual_unread_revision"]
    assert isinstance(new_revision, str) and int(new_revision) == int(revision) + 1
    assert marked_again["seen_seq"] == marked["seen_seq"]
    stale_clear = await _write_chat_view(remote, "clear_chat_unread", observed_revision=revision)
    assert stale_clear == marked_again
    cleared = await _write_chat_view(remote, "clear_chat_unread", observed_revision=new_revision)
    assert cleared["unread"] is False
    _ = await _user_chat_view(local, lambda view: view == cleared)


async def test_chat_view_preferences_use_the_current_host_and_survive_restart(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "ingress", tmp_path.resolve() / "host"
    source.mkdir()
    target.mkdir()
    source_port, target_port, source_peer, target_peer, source_gateway, target_gateway = (
        unused_tcp_port_factory() for _ in range(6)
    )
    origin, host = configure_user_relay(
        source,
        target,
        source_port,
        target_port,
        source_peer,
        target_peer,
        target_peer,
    )
    receiver = partial(start_host, target, host, browser_port=target_gateway)
    ingress = partial(start_host, source, origin, browser_port=source_gateway)
    async with (
        serve_fixture(source, "host.log", ingress),
        _chat_gateway_client(source_gateway) as remote,
        _chat_gateway_client(target_gateway) as local,
    ):
        async with serve_fixture(target, "host.log", receiver):
            for client in (local, remote):
                _ = await get_when(
                    client, "/api/agents", lambda response: response.status_code == 200
                )
            marked = await _exercise_chat_view(local, remote)

        async with serve_fixture(target, "restarted.log", receiver):
            for client in (local, remote):
                _ = await get_when(
                    client, "/api/agents", lambda response: response.status_code == 200
                )
            await _assert_chat_view_after_restart(local, remote, marked)

    with USER_SENDS_DB.read(target / "turn-activity.sqlite3", timeout_s=3) as conn:
        assert conn.execute("SELECT agent_uuid FROM user_sends").fetchall() == [(str(AGENT),)]
    with USER_SENDS_DB.read(source / "turn-activity.sqlite3", timeout_s=3) as conn:
        assert conn.execute("SELECT agent_uuid FROM user_sends").fetchall() == []


def _is_visible_assistant(row: dict[str, JsonValue]) -> bool:
    if row["kind"] != "assistant_message":
        return False
    meta = row.get("meta")
    reply_mode = meta.get("reply_mode") if isinstance(meta, dict) else None
    non_human = meta.get("non_human_wake") if isinstance(meta, dict) else False
    explicit = meta.get("explicit_visibility") if isinstance(meta, dict) else False
    source = row.get("source")
    payload = row["payload"]
    return (
        isinstance(payload, str)
        and evaluate_assistant_payload_visibility(
            payload,
            reply_mode=reply_mode if reply_mode in ("naive", "prefix", "bridge") else None,
            non_human_wake=bool(non_human),
            explicit_visibility=bool(explicit),
            source=source if isinstance(source, str) else None,
        ).user_facing
    )


async def _wait_for_latest_reply_seq(local: httpx.AsyncClient) -> str:
    timeline = await get_when(
        local,
        f"{_AGENT_ROUTE}/timeline",
        lambda response: any(_is_visible_assistant(row) for row in _timeline(response)),
    )
    latest = next(row for row in reversed(_timeline(timeline)) if _is_visible_assistant(row))
    position = latest["seq"]
    assert isinstance(position, str)
    return position
