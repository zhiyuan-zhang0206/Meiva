import asyncio
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict, cast

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.messages.reply_intent import REPLY_INVISIBLE_RESEND, REPLY_VISIBILITY_RESEND
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.host.transport.status import LiveHostUsage
from base.daemon.host_sdk import HostSDKClient, HostSDKError
from base.host.boundary.untyped import object_sequence
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    inbox_operation_id,
    request_digest,
)
from mmhr.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from mmhr.domain.timeline.visibility import evaluate_assistant_payload_visibility
from mmhr.storage.schemas.agent import AGENT_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    configure_node,
    get_when,
    save_node_config,
    serve_fixture,
    start_host,
    user_cli,
    write_user_cli_home,
)
from tests.integration.browser_http.node_fixture import (
    user_key as _node_key,
)

_AGENT_ROUTE = f"/api/agents/{AGENT}"
_WRONG_TOKEN = "wrong-fixture-token-00000000000000000000"  # noqa: S105


_RECEIPT = TypeAdapter(dict[str, object])
_HIDDEN = "private fixture reply"
_ITEMS = TypeAdapter(list[dict[str, JsonValue]])


class _Item(TypedDict):
    seq: str
    rev: str
    item_id: str
    kind: str
    status: str
    note_type: str | None
    note_harness: str | None
    source: str | None
    show_timestamp: bool
    payload: str
    body_state: str
    created_at: str | None
    started_at: str | None
    ended_at: str | None
    inbox_id: int | None
    turn_id: str | None
    parent_item_id: str | None
    meta: dict[str, JsonValue]


class _Page(TypedDict):
    head_seq: str
    head_rev: str
    items: list[_Item]
    next_before_seq: str | None
    next_after_seq: str | None
    active_turn_id: str | None
    run_status: str
    server_now: str


_PAGE = TypeAdapter(_Page)


def _seed_existing_user_receipt(home: Path) -> None:
    principal = OriginPrincipal(f"user:{CLUSTER}")
    key = OperationKey("existing-node-key")
    request = InboundRequest(AGENT, principal, key, InboxKind.USER, "already committed")
    operation = inbox_operation_id(AGENT, principal, key)
    database = home / "state" / "agents" / str(AGENT) / "agent.db"
    with AGENT_DB.write(database, timeout_s=2, darwin=False) as conn:
        _ = conn.execute(
            "INSERT INTO host_inbox "
            "(id, inbox_operation_id, principal, operation_key, digest, kind, content, delivery) "
            "VALUES (1, ?, ?, ?, ?, 'user', ?, 'steer')",
            (operation, principal.value, key.value, request_digest(request), request.content),
        )
        _ = conn.execute(
            "INSERT INTO timeline_items "
            "(seq, rev, item_id, kind, status, show_timestamp, payload, "
            "body_state, created_at, inbox_id, source, meta_json) "
            "VALUES (1, 1, 'inbox:1', 'user_message', 'pending', 1, ?, "
            "'available', '2026-12-12T00:00:00+00:00', 1, 'user', ?)",
            (request.content, json.dumps({"delivery": "steer"})),
        )
        _ = conn.execute(
            "INSERT INTO timeline_meta (singleton, rev) VALUES (1, 1) "
            "ON CONFLICT(singleton) DO UPDATE SET rev = MAX(timeline_meta.rev, 1)"
        )


async def test_node_user_keyspace_preserves_receipts(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, host_port)
    host = partial(start_host, home, config, browser_port=gateway_port)
    write_user_cli_home(home, gateway_port)
    async with (
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster_path = "/api/agents"
        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
        _seed_existing_user_receipt(home)
        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            _ = await _completed(web, 1, "reply 1: already committed")

        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            replay = await web.post(
                f"{_AGENT_ROUTE}/inbox",
                json={"operation_key": "existing-node-key", "content": "already committed"},
            )
            assert replay.status_code == 200
            assert _RECEIPT.validate_json(replay.content)["inserted"] is False
            assert _RECEIPT.validate_json(replay.content)["inbox_id"] == 1
            operation = ("send", str(AGENT), "a distinct new operation", "--source", "user")
            code, output, error = await user_cli(home, "agents", *operation, "--new-operation")
            assert code == 0, error
            accepted = _RECEIPT.validate_json(output)
            new_key = str(accepted["operation_key"])
            assert new_key.startswith("node-send-v2:") and error == ""
            assert accepted["inserted"] is True
            _ = await _completed(web, accepted["inbox_id"], "reply 2: a distinct new operation")
            code, output, error = await user_cli(
                home, "agents", *operation, "--client-message-id", new_key
            )
            assert (code, error) == (0, "")
            assert _RECEIPT.validate_json(output) == {
                **accepted,
                "inserted": False,
            }


async def _submit(client: httpx.AsyncClient, key: str, content: str) -> dict[str, object]:
    reply = await client.post(
        f"{_AGENT_ROUTE}/inbox", json={"operation_key": _node_key(key), "content": content}
    )
    assert reply.status_code == 200, reply.text
    return _RECEIPT.validate_json(reply.content)


def _item_visibility(item: dict[str, JsonValue] | _Item) -> tuple[str, bool]:
    meta = item.get("meta")
    reply_mode = meta.get("reply_mode") if isinstance(meta, dict) else None
    non_human = meta.get("non_human_wake") if isinstance(meta, dict) else False
    explicit = meta.get("explicit_visibility") if isinstance(meta, dict) else False
    source = item.get("source")
    payload = item.get("payload")
    if not isinstance(payload, str):
        return "", False
    vis = evaluate_assistant_payload_visibility(
        payload,
        reply_mode=reply_mode if reply_mode in ("naive", "prefix", "bridge") else None,
        non_human_wake=bool(non_human),
        explicit_visibility=bool(explicit),
        source=source if isinstance(source, str) else None,
    )
    return vis.display_text, vis.user_facing


def _turn_reply(items: list[_Item], inbox_id: object, expected_reply: str | None) -> _Item | None:
    idx = next((i for i, item in enumerate(items) if item["inbox_id"] == inbox_id), None)
    if idx is None:
        return None
    next_user = next(
        (i for i in range(idx + 1, len(items)) if items[i]["inbox_id"] is not None),
        len(items),
    )
    if expected_reply is None:
        return None
    for item in items[idx + 1 : next_user]:
        if item["kind"] != "assistant_message":
            continue
        display_text, user_facing = _item_visibility(item)
        if user_facing and display_text == expected_reply:
            return item
    return None


async def _completed(
    client: httpx.AsyncClient, inbox_id: object, expected_reply: str | None
) -> _Item:
    def ready(response: httpx.Response) -> bool:
        assert response.status_code == 200, response.text
        page = _PAGE.validate_json(response.content)
        items = page["items"]
        user = next((item for item in items if item["inbox_id"] == inbox_id), None)
        if user is None or user["status"] != "completed":
            return False
        if expected_reply is not None:
            return _turn_reply(items, inbox_id, expected_reply) is not None
        return page["run_status"] == "idle"

    response = await get_when(client, f"{_AGENT_ROUTE}/timeline", ready)
    entry = next(
        item
        for item in _PAGE.validate_json(response.content)["items"]
        if item["inbox_id"] == inbox_id
    )
    assert entry["status"] == "completed", entry
    return entry


def _assert_utc(item: _Item) -> None:
    stamp = item["created_at"]
    assert isinstance(stamp, str)
    assert datetime.fromisoformat(stamp).tzinfo == UTC


def _visibility_corrections(response: httpx.Response, text: str) -> list[_Item]:
    assert response.status_code == 200, response.text
    items = _PAGE.validate_json(response.content)["items"]
    return [
        item for item in items if item["source"] == "reply_visibility" and item["payload"] == text
    ]


async def _assert_one_visibility_correction(client: httpx.AsyncClient, text: str) -> None:
    response = await get_when(
        client,
        f"{_AGENT_ROUTE}/timeline",
        lambda reply: any(
            entry["status"] == "completed" for entry in _visibility_corrections(reply, text)
        ),
    )
    assert len(_visibility_corrections(response, text)) == 1


def _assert_cold_prefix_items(items: list[dict[str, JsonValue]]) -> None:
    public_replies = [
        (n, _item_visibility(n)[0])
        for n in items
        if n.get("kind") == "assistant_message" and _item_visibility(n)[1] is True
    ]
    assert [text for _n, text in public_replies if text == "public fixture reply"] == [
        "public fixture reply"
    ]
    notes = [
        n
        for n in items
        if n.get("kind") == "assistant_message" and _item_visibility(n)[0] == _HIDDEN
    ]
    assert notes
    assert all(_item_visibility(n)[1] is False for n in notes)
    assert all(text != _HIDDEN for _n, text in public_replies)
    unmarked = [n for n in items if n.get("payload") == "unmarked fixture reply"]
    assert [_item_visibility(n)[1] for n in unmarked] == [False]


async def test_prefix_replies_keep_only_explicit_public_text_across_host_restart(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, host_port)
    host = partial(start_host, home, config, browser_port=gateway_port)
    async with (
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        async with serve_fixture(home, "host-first.log", host):
            _ = await get_when(web, "/api/agents", lambda reply: reply.status_code == 200)
            shown = await _submit(web, "prefix-public", "render public fixture")
            public = await _completed(web, shown["inbox_id"], "public fixture reply")
            _assert_utc(public)
            for key, content, request in (
                ("prefix-hidden", "render private fixture", REPLY_INVISIBLE_RESEND),
                ("prefix-unmarked", "render unmarked fixture", REPLY_VISIBILITY_RESEND),
            ):
                item = await _submit(web, key, content)
                entry = await _completed(web, item["inbox_id"], None)
                _assert_utc(entry)
                await _assert_one_visibility_correction(web, request)
        async with serve_fixture(home, "host-cold.log", host):
            _ = await get_when(web, "/api/agents", lambda reply: reply.status_code == 200)
            assert await _completed(web, shown["inbox_id"], "public fixture reply") == public
            timeline = await web.get(f"{_AGENT_ROUTE}/timeline")
            for request in (REPLY_INVISIBLE_RESEND, REPLY_VISIBILITY_RESEND):
                assert len(_visibility_corrections(timeline, request)) == 1
            items = _ITEMS.validate_python(_RECEIPT.validate_json(timeline.content)["items"])
            _assert_cold_prefix_items(items)


async def _replay_and_continue(
    web: httpx.AsyncClient, first: dict[str, object], first_turn: _Item
) -> _Item:
    assert await _submit(web, "first-local", "first message") == {
        **first,
        "inserted": False,
    }
    assert await _completed(web, first["inbox_id"], "reply 1: first message") == first_turn
    second = await _submit(web, "second-local", "continued message")
    assert second["inserted"] is True
    second_turn = await _completed(web, second["inbox_id"], "reply 2: continued message")
    assert (second_turn["payload"], second_turn["source"]) == ("continued message", "user")
    assert await _submit(web, "second-local", "continued message") == {
        **second,
        "inserted": False,
    }
    changed = await web.post(
        f"{_AGENT_ROUTE}/inbox",
        json={"operation_key": _node_key("second-local"), "content": "different"},
    )
    assert changed.status_code == 409
    await _newest_first(web, first_turn, second_turn)
    return second_turn


async def _newest_first(client: httpx.AsyncClient, first: _Item, second: _Item) -> None:
    url = f"{_AGENT_ROUTE}/timeline"
    full = _PAGE.validate_json((await client.get(url)).content)
    assert len(full["items"]) >= 2
    first_seq = first["seq"]
    recent = _PAGE.validate_json((await client.get(url, params={"limit": 1})).content)
    assert len(recent["items"]) == 1
    assert recent["next_before_seq"] == recent["items"][0]["seq"]
    older = _PAGE.validate_json(
        (
            await client.get(url, params={"limit": 1, "before_seq": recent["next_before_seq"]})
        ).content
    )
    assert len(older["items"]) == 1
    assert int(older["items"][0]["seq"]) < int(recent["items"][0]["seq"])
    after = _PAGE.validate_json(
        (await client.get(url, params={"limit": 10, "after_seq": first_seq})).content
    )
    assert all(int(item["seq"]) > int(first_seq) for item in after["items"])
    assert any(item["item_id"] == second["item_id"] for item in after["items"])
    for params in (
        {"before_seq": second["seq"], "after_seq": first_seq},
        {"before_seq": "not-a-seq"},
        {"after_seq": "not-a-seq"},
    ):
        assert (await client.get(url, params=params)).status_code in (400, 422)


_USAGE = "/api/status/usage?hours=0"


async def _observed_usage(web: httpx.AsyncClient, *, completed: int) -> LiveHostUsage:
    def observed(reply: httpx.Response) -> bool:
        if reply.status_code != 200:
            return False
        activity = LiveHostUsage.model_validate_json(reply.content).activity
        return activity is not None and activity.completed == completed

    reply = await get_when(web, _USAGE, observed)
    assert reply.headers["cache-control"] == "no-store"
    return LiveHostUsage.model_validate_json(reply.content)


async def _assert_empty_usage(web: httpx.AsyncClient) -> None:
    empty = LiveHostUsage.model_validate_json((await web.get(_USAGE)).content)
    assert empty.activity is None and empty.running == 0
    assert (empty.tokens, empty.cost_usd, empty.subscription_cost_usd) == (None, None, None)
    assert (await web.get(_USAGE + "&hours=1")).status_code == 400
    assert (await web.get("/api/status/usage?hours=2")).status_code == 400
    assert (
        await web.get(_USAGE, headers={"Authorization": f"Bearer {_WRONG_TOKEN}"})
    ).status_code == 401


def _assert_usage_after_restart(one: LiveHostUsage, two: LiveHostUsage) -> None:
    assert two.activity is not None and two.activity.started == 2 and two.activity.agents == 1
    assert two.recording_since == one.recording_since


def _parse_receipts(rows: Sequence[object]) -> dict[int, dict[str, object]]:
    parsed: dict[int, dict[str, object]] = {}
    for raw_row in rows:
        assert isinstance(raw_row, tuple)
        row = cast("tuple[object, ...]", raw_row)
        inbox_id, result_json = row[0], row[1]
        assert isinstance(inbox_id, int) and isinstance(result_json, (str, bytes, bytearray))
        parsed[inbox_id] = _RECEIPT.validate_json(result_json)
    return parsed


async def test_node_gateway_cold_boot_resume_and_replay(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, host_port)
    host = partial(start_host, home, config, browser_port=gateway_port)
    async with (
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster_path = "/api/agents"
        async with serve_fixture(home, "host.log", host) as first_host:
            # A Host alone names its shown Agent in its first round.
            roster = await get_when(web, roster_path, lambda reply: b'"alias": 1' in reply.content)
            denied = await web.get(roster_path, headers={"Authorization": f"Bearer {_WRONG_TOKEN}"})
            assert denied.status_code == 401
            assert _RECEIPT.validate_json(roster.content) == {
                "agents": [
                    {
                        "agent": str(AGENT),
                        "harness": "claude_code",
                        "node": "mini",
                        "has_workspace": True,
                        "display_to_user": True,
                        "alias": 1,
                        "label": None,
                        "last_active_at": None,
                    }
                ],
                "unavailable_hosts": [],
            }
            await _assert_empty_usage(web)
            first = await _submit(web, "first-local", "first message")
            assert first["inserted"] is True
            first_turn = await _completed(web, first["inbox_id"], "reply 1: first message")
            assert first_turn["payload"] == "first message"
            one = await _observed_usage(web, completed=1)
            assert one.activity is not None and one.activity.started == 1
            first_host.kill()
            assert await first_host.wait() != 0

        with pytest.raises(httpx.ConnectError):
            _ = await web.get(roster_path)
        restart_port = unused_tcp_port_factory()
        web.base_url = httpx.URL(f"http://127.0.0.1:{restart_port}")
        restart = partial(start_host, home, config, browser_port=restart_port)
        async with serve_fixture(home, "host.log", restart):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            second_turn = await _replay_and_continue(web, first, first_turn)
            two = await _observed_usage(web, completed=2)
            _assert_usage_after_restart(one, two)

    database = home / "state" / "agents" / str(AGENT) / "agent.db"
    with AGENT_DB.read(database, timeout_s=2) as conn:
        rows = conn.execute(
            "SELECT i.inbox_id, t.result_json "
            "FROM host_projected_turns AS t "
            "JOIN host_projected_turn_inputs AS i ON i.turn_key = t.turn_key "
            "ORDER BY i.inbox_id"
        ).fetchall()
    assert first_turn["inbox_id"] is not None and second_turn["inbox_id"] is not None
    parsed = _parse_receipts(object_sequence(rows))
    first_result = parsed[first_turn["inbox_id"]]
    second_result = parsed[second_turn["inbox_id"]]
    session = str(first_result["session_id"])
    assert session == str(second_result["session_id"])
    assert first_result["provider_turn_id"] != second_result["provider_turn_id"]
    launches = (home / ".claude" / "launches").read_text(encoding="utf-8").splitlines()
    assert [line.split()[:2] for line in launches] == [["new", session], ["resume", session]]
    assert (home / "state" / "agents" / str(AGENT) / "agent.db").is_file()


async def _user_send(home: Path, agent: str, content: str) -> tuple[int, str, str]:
    return await user_cli(
        home,
        "agents",
        "send",
        agent,
        content,
        "--source",
        "user",
        "--client-message-id",
        _node_key("cli-operation"),
    )


async def _assert_unknown_alias_refused(home: Path) -> None:
    # The host resolves aliases; one it does not list is the gateway's 404, nothing sent.
    code, out, error = await _user_send(home, "999", "unknown alias")
    assert (code, out) == (1, "") and "404" in error, error


async def test_user_cli_alias_uuid_replay_and_gateway_failure(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, host_port, numbered=True)
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    write_user_cli_home(home, gateway_port)
    code, out, error = await user_cli(home, "agents", "ls")
    assert (code, out, error) == (1, "", "meiva agents: host is unreachable\n")
    host = partial(start_host, home, config, browser_port=gateway_port)
    async with httpx.AsyncClient(
        base_url=gateway_url,
        headers={"Authorization": f"Bearer {HOST_TOKEN}"},
        trust_env=False,
    ) as web:
        roster_path = "/api/agents"
        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            code, out, error = await user_cli(home, "agents", "ls", "--query", "42")
            assert (code, error) == (0, "")
            assert str(AGENT) in out
            await _assert_unknown_alias_refused(home)

            code, out, error = await _user_send(home, "42", "first CLI message")
            assert (code, error) == (0, "")
            receipt = _RECEIPT.validate_json(out)
            assert receipt["inserted"] is True

            code, out, error = await _user_send(home, str(AGENT), "first CLI message")
            assert (code, error) == (0, "")
            assert _RECEIPT.validate_json(out) == {**receipt, "inserted": False}

            code, out, error = await _user_send(home, "42", "changed")
            assert (code, out) == (1, "") and "409" in error, error

            first = await _completed(web, receipt["inbox_id"], "reply 1: first CLI message")
            await _assert_cli_timeline(home, first)

    code, out, error = await user_cli(home, "agents", "ls")
    assert (code, out, error) == (1, "", "meiva agents: host is unreachable\n")


async def test_node_gateway_works_with_peer_interface_absent(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port, peer_port = (unused_tcp_port_factory() for _ in range(3))
    config = configure_node(home, host_port)
    node = _RECEIPT.validate_json(config.read_bytes())
    node["peer"] = {
        "host": "192.0.2.23",
        "protected_peer_network": "192.0.2.0/24",
        "port": peer_port,
        "endpoints": {},
    }
    save_node_config(home, config, node)
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        _ = await get_when(web, "/api/agents", lambda response: response.status_code == 200)
        accepted = await _submit(web, "local-without-peer", "local without peer")
        _ = await _completed(web, accepted["inbox_id"], "reply 1: local without peer")

    assert "Side service other Hosts is degraded" in (home / "logs" / "host.jsonl").read_text(
        encoding="utf-8"
    )


async def test_host_shutdown_interrupts_active_turn_and_preserves_queued_input(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, host_port)
    provider = home / ".claude"
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ) as host,
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster = "/api/agents"
        _ = await get_when(web, roster, lambda reply: reply.status_code == 200)
        first = await _submit(web, "drain-active", "fixture interruptible wait")
        timeline = f"{_AGENT_ROUTE}/timeline"
        # The second input must arrive after the first turn has claimed the first one;
        # sent earlier, both join one turn and the second never stays pending.
        _ = await _wait_for_interruptible_turn(web, timeline, provider)
        pending = await web.post(
            f"{_AGENT_ROUTE}/inbox",
            json={
                "operation_key": _node_key("drain-queued"),
                "content": "queued during active turn",
                "delivery": "queue",
            },
        )
        assert pending.status_code == 200, pending.text
        queued = _RECEIPT.validate_json(pending.content)

        def taken(reply: httpx.Response) -> bool:
            if not any(file.stat().st_size for file in provider.glob("projects/*/*.jsonl")):
                return False
            page = _PAGE.validate_json(reply.content)
            users = [row for row in page["items"] if row["inbox_id"] is not None]
            return page["run_status"] == "running" and [
                (row["inbox_id"], row["status"]) for row in users
            ] == [(first["inbox_id"], "completed"), (queued["inbox_id"], "pending")]

        _ = await get_when(web, timeline, taken)
        host.terminate()
        await _until_browser_listener_stops(web, roster)
        assert await asyncio.wait_for(host.wait(), timeout=10) == 0

    database = home / "state" / "agents" / str(AGENT) / "agent.db"
    with AGENT_DB.read(database, timeout_s=2) as conn:
        # A stop cancels the running turn (the drain is the user quiesce before a restart, not
        # SIGTERM). The interrupted turn is projected and queued input stays available for delivery.
        states = conn.execute(
            """
            SELECT i.inbox_id, t.status, t.failure_reason
            FROM host_projected_turns AS t
            JOIN host_projected_turn_inputs AS i ON i.turn_key = t.turn_key
            ORDER BY i.inbox_id
            """
        )
        assert states.fetchall() == [(first["inbox_id"], "interrupted", "interrupted")]
        assert conn.execute(
            "SELECT COUNT(*) FROM host_inbox WHERE id = ?", (queued["inbox_id"],)
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT COUNT(*) FROM host_projected_turn_inputs WHERE inbox_id = ?",
            (queued["inbox_id"],),
        ).fetchone() == (0,)
    assert len((provider / "launches").read_text(encoding="utf-8").splitlines()) == 1


async def _until_browser_listener_stops(web: httpx.AsyncClient, path: str) -> None:
    async with asyncio.timeout(30):
        while True:
            try:
                reply = await web.get(path)
            except httpx.TransportError:
                return
            if reply.status_code == 503:
                return
            await asyncio.sleep(0.05)


def _turn_interrupted(reply: httpx.Response) -> bool:
    return reply.status_code == 200 and any(
        item["status"] == "interrupted" or item["meta"].get("failure_reason") == "interrupted"
        for item in _PAGE.validate_json(reply.content)["items"]
    )


async def _wait_for_interruptible_turn(
    web: httpx.AsyncClient, timeline: str, provider: Path
) -> str:
    active_page = await get_when(
        web,
        timeline,
        lambda response: (
            response.status_code == 200
            and _RECEIPT.validate_json(response.content)["active_turn_id"] is not None
            and any(
                "fixture interruptible wait" in path.read_text()
                for path in provider.glob("projects/*/*.jsonl")
            )
        ),
    )
    turn_id = _RECEIPT.validate_json(active_page.content)["active_turn_id"]
    assert isinstance(turn_id, str)
    return turn_id


async def test_stopping_a_claimed_turn_over_http_survives_cold_boot(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home, provider = tmp_path.resolve(), tmp_path.resolve() / ".claude"
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    host = partial(start_host, home, configure_node(home, host_port), browser_port=gateway_port)
    timeline, roster = f"{_AGENT_ROUTE}/timeline", "/api/agents"
    headers = {"Authorization": f"Bearer {HOST_TOKEN}"}
    async with (
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers=headers,
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster, lambda reply: reply.status_code == 200)
            warm = await _submit(web, "before-cancel", "warm")
            _ = await _completed(web, warm["inbox_id"], "reply 1: warm")
            _ = await _submit(web, "active-for-cancel", "fixture interruptible wait")
            turn_id = await _wait_for_interruptible_turn(web, timeline, provider)
            stop = f"{_AGENT_ROUTE}/turns/{turn_id}/cancel"
            running = LiveHostUsage.model_validate_json((await web.get(_USAGE)).content)
            assert (
                running.running == 1
                and running.activity is not None
                and running.activity.started >= 1
            )
            unknown = await web.post(f"{_AGENT_ROUTE}/turns/unknown-turn/cancel")
            assert unknown.status_code == 200
            assert _RECEIPT.validate_json(unknown.content) == {
                "agent": str(AGENT),
                "turn_id": "unknown-turn",
                "cancel_requested": False,
            }
            assert (
                await web.post(stop, headers={"Authorization": f"Bearer {_WRONG_TOKEN}"})
            ).status_code == 401
            requested = await web.post(stop)
            assert requested.status_code == 200
            assert _RECEIPT.validate_json(requested.content) == {
                "agent": str(AGENT),
                "turn_id": turn_id,
                "cancel_requested": True,
            }
            queued = await _submit(web, "queued-after-cancel", "next")
            _ = await get_when(web, timeline, _turn_interrupted)
            _ = await _completed(web, queued["inbox_id"], "reply 2: next")

        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster, lambda reply: reply.status_code == 200)
            old_turn = await web.post(stop)
            assert old_turn.status_code == 200
            assert _RECEIPT.validate_json(old_turn.content) == {
                "agent": str(AGENT),
                "turn_id": turn_id,
                "cancel_requested": False,
            }
            items = _PAGE.validate_json((await web.get(timeline)).content)["items"]
            users = [item for item in items if item["inbox_id"] is not None]
            assert [item["status"] for item in users[:3]] == [
                "completed",
                "completed",
                "completed",
            ]
            assert _turn_interrupted(await web.get(timeline))

    # The in-band interrupt kept the CLI: the queued input ran in the same process.
    assert len((provider / "launches").read_text(encoding="utf-8").splitlines()) == 1


async def test_harness_tool_sdk_uses_the_local_agent_authority(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    with TemporaryDirectory(prefix="mh-sdk.", dir="/tmp") as directory:
        await _probe_harness_sdk(Path(directory).resolve(), unused_tcp_port_factory)


async def _probe_harness_sdk(home: Path, unused_tcp_port_factory: Callable[[], int]) -> None:
    host_port, gateway_port, peer_port = (unused_tcp_port_factory() for _ in range(3))
    config = configure_node(home, host_port, sdk_peer_port=peer_port, numbered=True)
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        _ = await get_when(web, "/api/agents", lambda reply: reply.status_code == 200)
        unmanaged = HostSDKClient(home / "run" / "host-sdk.sock")
        with pytest.raises(HostSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(unmanaged.identity)

        first = await _submit(web, "call-node-sdk", f"sdk send to 43:{OTHER_AGENT}")
        _ = await _completed(web, first["inbox_id"], str(AGENT))
        timeline = f"/api/agents/{OTHER_AGENT}/timeline"
        peer_page = await get_when(
            web,
            timeline,
            lambda reply: (
                reply.status_code == 200
                and any(
                    item["kind"] == "system_note"
                    and item["note_type"] == "peer_message"
                    and item["status"] == "completed"
                    for item in _PAGE.validate_json(reply.content)["items"]
                )
            ),
        )
        notes = [
            entry
            for entry in _PAGE.validate_json(peer_page.content)["items"]
            if entry["kind"] == "system_note" and entry["inbox_id"] is not None
        ]
        assert {entry["note_type"] for entry in notes} == {"peer_message"}
        database = home / "state" / "agents" / str(OTHER_AGENT) / "agent.db"
        with AGENT_DB.read(database, timeout_s=3) as conn:
            assert conn.execute("SELECT principal, operation_key FROM host_inbox").fetchall() == [
                (f"agent:{AGENT}", "fixture-sdk-send"),
            ]
            assert conn.execute("SELECT content FROM host_inbox").fetchall() == [
                ("hello through SDK",)
            ]


async def test_browser_session_survives_host_restart_and_logout_is_durable(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    gateway_port, host_port = (unused_tcp_port_factory() for _ in range(2))
    # Only a page at a public name has to sign in.
    origin = "https://public.example.test"
    config = configure_node(tmp_path, host_port)
    options = ("--browser-origin", origin)
    start = partial(start_host, tmp_path, config, browser_port=gateway_port, options=options)
    headers = {
        "Host": "public.example.test",
        "X-Meiva-Browser-Origin": origin,
        "Origin": origin,
        "X-Forwarded-Proto": "https",
    }
    auth = "/api/auth"
    base = f"http://127.0.0.1:{gateway_port}"
    async with httpx.AsyncClient(base_url=base, headers=headers, trust_env=False) as browser:
        async with serve_fixture(tmp_path, "host.log", start):
            _ = await get_when(browser, f"{auth}/check", lambda r: r.status_code == 200)
            login = await browser.post(
                f"{auth}/login", headers={"Authorization": f"Bearer {HOST_TOKEN}"}
            )
            assert login.status_code == 200
            cookie = login.headers["set-cookie"].split(";", 1)[0]
            # The tunnel ends TLS in front, so the cookie is sent back by hand over this socket.
            browser.headers["Cookie"] = cookie
        async with serve_fixture(tmp_path, "host.log", start):
            assert (
                await get_when(browser, f"{auth}/check", lambda r: r.status_code == 200)
            ).json() == {"authenticated": True}
            assert (
                await browser.post(f"{auth}/logout", headers={"Origin": "https://other.test"})
            ).status_code == 403
            assert (await browser.get(f"{auth}/check")).json() == {"authenticated": True}
            assert (await browser.post(f"{auth}/logout")).status_code == 200
        async with serve_fixture(tmp_path, "host.log", start):
            browser.headers["Cookie"] = cookie
            assert (
                await get_when(browser, f"{auth}/check", lambda r: r.status_code == 200)
            ).json() == {"authenticated": False}


async def _assert_cli_timeline(home: Path, first: _Item) -> None:
    code, out, error = await user_cli(home, "agents", "timeline", "42", "--limit", "1")
    assert (code, error) == (0, "")
    last_page = _PAGE.validate_json(out)
    assert len(last_page["items"]) == 1
    head_seq = last_page["head_seq"]
    code, out, error = await user_cli(home, "agents", "timeline", str(AGENT), "--after", head_seq)
    assert (code, error) == (0, "")
    assert _PAGE.validate_json(out)["items"] == []
    assert int(first["seq"]) <= int(head_seq)
