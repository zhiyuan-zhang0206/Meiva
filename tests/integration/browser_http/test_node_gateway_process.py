import asyncio
import json
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, NotRequired, TypedDict

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    inbox_operation_id,
    request_digest,
)
from base.agents.incarnation.host_sdk import HostSDKClient, HostSDKError
from base.api_contracts.status import LiveHostUsage
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
)
from base.db.sqlite.write import read_transaction, write_transaction
from tests.integration.browser_http.node_fixture import (
    GATEWAY_TOKEN,
    HOST_TOKEN,
    configure_node,
    get_when,
    operator_cli,
    serve_fixture,
    start_host,
    write_cluster_token,
)
from tests.integration.browser_http.node_fixture import (
    operator_key as _node_key,
)

_AGENT_ROUTE = f"/api/agents/{AGENT}"


_RECEIPT = TypeAdapter(dict[str, object])
_HIDDEN = "private fixture reply"
_ITEMS = TypeAdapter(list[dict[str, JsonValue]])


class _Result(TypedDict):
    session_id: str
    provider_turn_id: str


class _Entry(TypedDict):
    inbox_id: int
    cancel_requested: NotRequired[bool]
    input: str
    input_source: Literal["operator", "other"]
    status: str
    result: _Result | None
    reply: str | None
    publication_id: NotRequired[int | None]
    input_created_at: NotRequired[str]
    reply_created_at: NotRequired[str]


class _Page(TypedDict):
    entries: list[_Entry]
    next_after_id: int | None


_PAGE = TypeAdapter(_Page)


class _BeforePage(TypedDict):
    entries: list[_Entry]
    next_before_id: int | None


_BEFORE_PAGE = TypeAdapter(_BeforePage)


def _seed_existing_operator_receipt(home: Path) -> None:
    principal = OriginPrincipal(f"operator:{CLUSTER}")
    key = OperationKey("existing-node-key")
    request = InboundRequest(AGENT, principal, key, "chat", "already committed")
    operation = inbox_operation_id(AGENT, principal, key)
    database = home / "state" / "agents" / str(AGENT) / "agent.db"
    with write_transaction(database, timeout_s=2, darwin=False) as conn:
        _ = conn.execute(
            "INSERT INTO host_inbox (id, inbox_operation_id, principal, kind, content) "
            "VALUES (1, ?, ?, 'chat', ?)",
            (operation, principal.value, request.content),
        )
        _ = conn.execute(
            "INSERT INTO host_inbox_receipts "
            "(principal, operation_key, digest, inbox_id, inbox_operation_id) "
            "VALUES (?, ?, ?, 1, ?)",
            (principal.value, key.value, request_digest(request), operation),
        )


async def test_node_operator_keyspace_preserves_receipts_and_refuses_old_keys(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, host_port)
    host = partial(start_host, home, config, browser_port=gateway_port)
    _ = (home / "operator.json").write_text(
        json.dumps(
            {
                "url": f"http://127.0.0.1:{gateway_port}",
                "token_file": str(home / "gateway-token"),
            }
        ),
        encoding="utf-8",
    )
    async with (
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster_path = "/api/agents"
        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
        _seed_existing_operator_receipt(home)
        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            _ = await _completed(web, 1, "reply 1: already committed")

        old = "node-send-v1:8daba1af-3fef-4418-886a-cb3f3331c105"
        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            for key in ("opaque-old-retry", old):
                blocked = await web.post(
                    f"{_AGENT_ROUTE}/inbox", json={"operation_key": key, "content": "unknown"}
                )
                assert blocked.status_code == 409
                assert blocked.json() == {
                    "error": "legacy operator operation is fenced for reconciliation",
                    "code": "legacy_operation_fenced",
                }
            replay = await web.post(
                f"{_AGENT_ROUTE}/inbox",
                json={"operation_key": "existing-node-key", "content": "already committed"},
            )
            assert replay.status_code == 200
            assert _RECEIPT.validate_json(replay.content)["inserted"] is False
            assert _RECEIPT.validate_json(replay.content)["inbox_id"] == 1
            operation = ("send", str(AGENT), "a distinct new operation", "--source", "user")
            code, output, error = await operator_cli(home, *operation, "--client-message-id", old)
            assert (code, output) == (1, "")
            assert "legacy operation requires reconciliation" in error
            code, output, error = await operator_cli(home, *operation, "--new-operation")
            assert code == 0, error
            accepted = _RECEIPT.validate_json(output)
            new_key = str(accepted["operation_key"])
            assert new_key.startswith("node-send-v2:") and error.endswith(f"{new_key}\n")
            assert accepted["inserted"] is True
            _ = await _completed(web, accepted["inbox_id"], "reply 2: a distinct new operation")
            code, output, error = await operator_cli(
                home, *operation, "--client-message-id", new_key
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


async def _completed(
    client: httpx.AsyncClient, inbox_id: object, expected_reply: str | None
) -> _Entry:
    def ready(response: httpx.Response) -> bool:
        assert response.status_code == 200, response.text
        page = _PAGE.validate_json(response.content)
        return any(
            entry["inbox_id"] == inbox_id and entry["status"] not in {"received", "running"}
            for entry in page["entries"]
        )

    response = await get_when(client, f"{_AGENT_ROUTE}/timeline", ready)
    page = _PAGE.validate_json(response.content)
    entry = next(entry for entry in page["entries"] if entry["inbox_id"] == inbox_id)
    assert entry["status"] == "completed", entry
    assert entry["reply"] == expected_reply
    return entry


def _assert_utc(entry: _Entry, key: Literal["input_created_at", "reply_created_at"]) -> None:
    stamp = entry.get(key)
    assert isinstance(stamp, str)
    assert datetime.fromisoformat(stamp).tzinfo == UTC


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
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        async with serve_fixture(home, "host-first.log", host):
            _ = await get_when(web, "/api/agents", lambda reply: reply.status_code == 200)
            shown = await _submit(web, "prefix-public", "render public fixture")
            withheld = await _submit(web, "prefix-hidden", "render private fixture")
            unmarked = await _submit(web, "prefix-unmarked", "render unmarked fixture")
            public = await _completed(web, shown["inbox_id"], "public fixture reply")
            assert public.get("publication_id") is not None
            _assert_utc(public, "input_created_at")
            _assert_utc(public, "reply_created_at")
            for item in (withheld, unmarked):
                entry = await _completed(web, item["inbox_id"], None)
                assert "publication_id" in entry and entry["publication_id"] is None
                _assert_utc(entry, "input_created_at")
                assert "reply_created_at" not in entry
        async with serve_fixture(home, "host-cold.log", host):
            _ = await get_when(web, "/api/agents", lambda reply: reply.status_code == 200)
            assert await _completed(web, shown["inbox_id"], "public fixture reply") == public
            timeline = await web.get(f"{_AGENT_ROUTE}/timeline")
            assert timeline.status_code == 200
            # A withheld reply is never published; it stays a private Details note.
            entries = _ITEMS.validate_python(_RECEIPT.validate_json(timeline.content)["entries"])
            items = [n for e in entries for n in _ITEMS.validate_python(e.get("work_items", []))]
            notes = [n for n in items if n.get("payload") == _HIDDEN]
            assert all(entry.get("reply") != _HIDDEN for entry in entries) and notes
            assert all((n["kind"], n.get("user_facing")) == ("agent_chat", False) for n in notes)
            assert "unmarked fixture reply" not in timeline.text


async def _replay_and_continue(
    web: httpx.AsyncClient, first: dict[str, object], first_turn: _Entry
) -> _Entry:
    assert await _submit(web, "first-local", "first message") == {
        **first,
        "inserted": False,
    }
    assert await _completed(web, first["inbox_id"], "reply 1: first message") == first_turn
    second = await _submit(web, "second-local", "continued message")
    assert second["inserted"] is True
    second_turn = await _completed(web, second["inbox_id"], "reply 2: continued message")
    assert (second_turn["input"], second_turn["input_source"]) == ("continued message", "operator")
    assert await _submit(web, "second-local", "continued message") == {
        **second,
        "inserted": False,
    }
    changed = await web.post(
        f"{_AGENT_ROUTE}/inbox",
        json={"operation_key": _node_key("second-local"), "content": "different"},
    )
    assert changed.status_code == 409
    page = await web.get(f"{_AGENT_ROUTE}/timeline", params={"limit": 1})
    assert _PAGE.validate_json(page.content) == {
        "entries": [first_turn],
        "next_after_id": first_turn["inbox_id"],
    }
    tail = await web.get(
        f"{_AGENT_ROUTE}/timeline", params={"limit": 1, "after_id": first_turn["inbox_id"]}
    )
    assert _PAGE.validate_json(tail.content) == {
        "entries": [second_turn],
        "next_after_id": None,
    }
    await _newest_first(web, first_turn, second_turn)
    return second_turn


async def _newest_first(client: httpx.AsyncClient, first: _Entry, second: _Entry) -> None:
    url = f"{_AGENT_ROUTE}/timeline"
    recent = await client.get(url, params={"order": "desc", "limit": 1})
    assert _BEFORE_PAGE.validate_json(recent.content) == {
        "entries": [second],
        "next_before_id": second["inbox_id"],
    }
    older = await client.get(
        url, params={"order": "desc", "limit": 1, "before_id": second["inbox_id"]}
    )
    assert _BEFORE_PAGE.validate_json(older.content) == {"entries": [first], "next_before_id": None}
    for params in (
        {"order": "desc", "after_id": 0},
        {"order": "asc", "before_id": 2},
        {"order": "desc", "before_id": 0},
    ):
        assert (await client.get(url, params=params)).status_code == 400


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
        await web.get(_USAGE, headers={"Authorization": f"Bearer {HOST_TOKEN}"})
    ).status_code == 401


def _assert_usage_after_restart(one: LiveHostUsage, two: LiveHostUsage) -> None:
    assert two.activity is not None and two.activity.started == 2 and two.activity.agents == 1
    assert two.recording_since == one.recording_since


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
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster_path = "/api/agents"
        async with serve_fixture(home, "host.log", host) as first_host:
            roster = await get_when(web, roster_path, lambda response: response.status_code == 200)
            denied = await web.get(roster_path, headers={"Authorization": f"Bearer {HOST_TOKEN}"})
            assert denied.status_code == 401
            assert _RECEIPT.validate_json(roster.content) == {
                "agents": [
                    {
                        "agent": str(AGENT),
                        "harness": "claude_code",
                        "node": "mini",
                        "display_to_user": True,
                        "alias": None,
                        "label": None,
                    }
                ]
            }
            await _assert_empty_usage(web)
            first = await _submit(web, "first-local", "first message")
            assert first["inserted"] is True
            first_turn = await _completed(web, first["inbox_id"], "reply 1: first message")
            assert first_turn["input"] == "first message"
            one = await _observed_usage(web, completed=1)
            assert one.activity is not None and one.activity.started == 1
            first_host.kill()
            assert await first_host.wait() != 0

        with pytest.raises(httpx.ConnectError):
            _ = await web.get(roster_path)
        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            second_turn = await _replay_and_continue(web, first, first_turn)
            two = await _observed_usage(web, completed=2)
            _assert_usage_after_restart(one, two)

    first_result, second_result = first_turn["result"], second_turn["result"]
    assert first_result is not None and second_result is not None
    session = first_result["session_id"]
    assert session == second_result["session_id"]
    assert first_result["provider_turn_id"] != second_result["provider_turn_id"]
    launches = (home / ".claude" / "launches").read_text(encoding="utf-8").splitlines()
    assert [line.split()[:2] for line in launches] == [["new", session], ["resume", session]]
    assert (home / "state" / "agents" / str(AGENT) / "agent.db").is_file()


async def _operator_send(home: Path, agent: str, content: str) -> tuple[int, str, str]:
    return await operator_cli(
        home,
        "send",
        agent,
        content,
        "--source",
        "user",
        "--client-message-id",
        _node_key("cli-operation"),
    )


async def _assert_unknown_alias_refused(home: Path) -> None:
    # The host resolves agent numbers; one it does not list is the gateway's 404, nothing sent.
    code, out, error = await _operator_send(home, "999", "unknown alias")
    assert (code, out, error) == (1, "", "meiva agents: Node gateway returned HTTP 404\n")


async def test_operator_cli_alias_uuid_replay_and_gateway_failure(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, host_port, legacy_aliases=True)
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    operator_file = home / "operator.json"
    operator: dict[str, object] = {
        "url": gateway_url,
        "token_file": str(home / "gateway-token"),
    }
    _ = operator_file.write_text(json.dumps(operator), encoding="utf-8")
    code, out, error = await operator_cli(home, "ls")
    assert (code, out, error) == (1, "", "meiva agents: Node gateway is unreachable\n")
    host = partial(start_host, home, config, browser_port=gateway_port)
    async with httpx.AsyncClient(
        base_url=gateway_url,
        headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        trust_env=False,
    ) as web:
        roster_path = "/api/agents"
        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            code, out, error = await operator_cli(home, "ls", "--query", "42")
            assert (code, error) == (0, "")
            assert out.splitlines()[-1] == f"42\t{AGENT}\tmini\tclaude_code\tyes\t-"
            await _assert_unknown_alias_refused(home)

            code, out, error = await _operator_send(home, "42", "first CLI message")
            assert (code, error) == (0, "")
            receipt = _RECEIPT.validate_json(out)
            assert receipt["inserted"] is True

            code, out, error = await _operator_send(home, str(AGENT), "first CLI message")
            assert (code, error) == (0, "")
            assert _RECEIPT.validate_json(out) == {**receipt, "inserted": False}

            code, out, error = await _operator_send(home, "42", "changed")
            assert (code, out, error) == (1, "", "meiva agents: Node gateway returned HTTP 409\n")

            first = await _completed(web, receipt["inbox_id"], "reply 1: first CLI message")
            code, out, error = await operator_cli(home, "timeline", "42", "--limit", "1")
            assert (code, error) == (0, "")
            assert _PAGE.validate_json(out) == {"entries": [first], "next_after_id": None}
            code, out, error = await operator_cli(
                home, "timeline", str(AGENT), "--after-id", str(first["inbox_id"])
            )
            assert (code, error) == (0, "")
            assert _PAGE.validate_json(out) == {"entries": [], "next_after_id": None}

    code, out, error = await operator_cli(home, "ls")
    assert (code, out, error) == (1, "", "meiva agents: Node gateway is unreachable\n")


async def test_node_gateway_works_with_peer_interface_absent(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port, peer_port = (unused_tcp_port_factory() for _ in range(3))
    config = configure_node(home, host_port)
    node = _RECEIPT.validate_json(config.read_bytes())
    key_path = home / "peer-key"
    _ = key_path.write_text(KEYS["mini"].private_bytes_raw().hex(), encoding="ascii")
    key_path.chmod(0o600)
    node["peer"] = {
        "host": "192.0.2.23",
        "protected_peer_network": "192.0.2.0/24",
        "port": peer_port,
        "node_key_file": str(key_path),
        "cluster_token_file": str(write_cluster_token(home)),
        "endpoints": {},
    }
    _ = config.write_text(json.dumps(node), encoding="utf-8")
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        _ = await get_when(web, "/api/agents", lambda response: response.status_code == 200)
        accepted = await _submit(web, "local-without-peer", "local without peer")
        _ = await _completed(web, accepted["inbox_id"], "reply 1: local without peer")

    assert "Peer listener is waiting for its configured interface" in (
        home / "logs" / "host.jsonl"
    ).read_text(encoding="utf-8")


async def test_host_shutdown_interrupts_active_turn_and_its_steered_input(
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
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster = "/api/agents"
        _ = await get_when(web, roster, lambda reply: reply.status_code == 200)
        first = await _submit(web, "drain-active", "fixture stream reply")
        queued = await _submit(web, "drain-queued", "queued during active turn")
        _ = await get_when(
            web,
            f"{_AGENT_ROUTE}/timeline",
            lambda reply: (
                reply.status_code == 200
                and any(file.stat().st_size for file in provider.glob("projects/*/*.jsonl"))
            ),
        )
        page = _PAGE.validate_json((await web.get(f"{_AGENT_ROUTE}/timeline")).content)
        assert [(row["inbox_id"], row["status"]) for row in page["entries"]] == [
            (first["inbox_id"], "running"),
            (queued["inbox_id"], "received"),
        ]
        (project,) = (provider / "projects").iterdir()
        host.terminate()
        await _until_browser_listener_stops(web, roster)
        assert host.returncode is None
        (project / "release-stream-fixture").touch()
        assert await asyncio.wait_for(host.wait(), timeout=10) == 0

    database = home / "state" / "agents" / str(AGENT) / "agent.db"
    with read_transaction(database, timeout_s=2) as conn:
        # A stop cancels the running turn (the drain is the operator quiesce before a restart, not
        # SIGTERM). The queued message was steered into that turn, so it settles with it as
        # interrupted rather than being left reconciliation_required, which would block the lane.
        states = conn.execute(
            "SELECT inbox_id, status, failure_reason FROM host_turns ORDER BY inbox_id"
        )
        assert states.fetchall() == [
            (first["inbox_id"], "failed", "interrupted"),
            (queued["inbox_id"], "failed", "interrupted"),
        ]
        assert conn.execute(
            "SELECT COUNT(*) FROM host_inbox WHERE id = ?", (queued["inbox_id"],)
        ).fetchone() == (1,)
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
        item["status"] == "failed" and item.get("cancel_requested")
        for item in _PAGE.validate_json(reply.content)["entries"]
    )


async def test_stopping_a_claimed_turn_over_http_survives_cold_boot(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home, provider = tmp_path.resolve(), tmp_path.resolve() / ".claude"
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    host = partial(start_host, home, configure_node(home, host_port), browser_port=gateway_port)
    timeline, roster = f"{_AGENT_ROUTE}/timeline", "/api/agents"
    headers = {"Authorization": f"Bearer {GATEWAY_TOKEN}"}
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
            first = await _submit(web, "active-for-cancel", "fixture interruptible wait")
            stop = f"{_AGENT_ROUTE}/turns/{first['inbox_id']}/cancel"
            _ = await get_when(
                web,
                timeline,
                lambda r: (
                    r.status_code == 200
                    and any(
                        "fixture interruptible wait" in f.read_text()
                        for f in provider.glob("projects/*/*.jsonl")
                    )
                ),
            )
            running = LiveHostUsage.model_validate_json((await web.get(_USAGE)).content)
            assert (
                running.running == 1
                and running.activity is not None
                and running.activity.started >= 1
            )
            assert (await web.post(f"{_AGENT_ROUTE}/turns/999/cancel")).status_code == 404
            assert (
                await web.post(stop, headers={"Authorization": f"Bearer {HOST_TOKEN}"})
            ).status_code == 401
            requested = await web.post(stop)
            assert requested.status_code == 200
            assert _RECEIPT.validate_json(requested.content) == {
                "agent": str(AGENT),
                "inbox_id_decimal": str(first["inbox_id"]),
                "status": "running",
                "cancel_requested": True,
            }
            queued = await _submit(web, "queued-after-cancel", "next")
            _ = await get_when(web, timeline, _turn_interrupted)
            _ = await _completed(web, queued["inbox_id"], "reply 2: next")

        async with serve_fixture(home, "host.log", host):
            _ = await get_when(web, roster, lambda reply: reply.status_code == 200)
            result = _RECEIPT.validate_json((await web.post(stop)).content)
            assert result["cancel_requested"] is True and result["status"] == "failed"
            entries = _PAGE.validate_json((await web.get(timeline)).content)["entries"]
            assert [entry["status"] for entry in entries[:3]] == [
                "completed",
                "failed",
                "completed",
            ]
            assert all(entry["status"] != "reconciliation_required" for entry in entries)

    # The in-band interrupt kept the CLI: the queued input ran in the same process.
    assert len((provider / "launches").read_text(encoding="utf-8").splitlines()) == 1


async def test_harness_tool_sdk_uses_the_local_agent_authority(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    with TemporaryDirectory(prefix="mh-sdk.", dir="/tmp") as directory:
        await _probe_harness_sdk(Path(directory).resolve(), unused_tcp_port_factory)


async def _probe_harness_sdk(home: Path, unused_tcp_port_factory: Callable[[], int]) -> None:
    host_port, gateway_port, peer_port = (unused_tcp_port_factory() for _ in range(3))
    config = configure_node(home, host_port, sdk_peer_port=peer_port, legacy_aliases=True)
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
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
                    item["status"] == "completed"
                    for item in _PAGE.validate_json(reply.content)["entries"]
                )
            ),
        )
        assert {
            entry["input_source"] for entry in _PAGE.validate_json(peer_page.content)["entries"]
        } == {
            "other",
        }
        database = home / "state" / "agents" / str(OTHER_AGENT) / "agent.db"
        with read_transaction(database, timeout_s=3) as conn:
            assert conn.execute(
                "SELECT principal, operation_key FROM host_inbox_receipts"
            ).fetchall() == [
                (f"agent:{AGENT}", "fixture-sdk-send"),
            ]
            assert conn.execute("SELECT content FROM host_inbox").fetchall() == [
                ("hello through SDK",)
            ]


async def test_browser_session_survives_host_restart_and_logout_is_durable(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    gateway_port, host_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    origin = f"http://127.0.0.1:{gateway_port}"
    config = configure_node(tmp_path, host_port)
    start = partial(start_host, tmp_path, config, browser_port=gateway_port, browser_origin=origin)
    headers = {"X-Meiva-Browser-Origin": origin, "Origin": origin}
    auth = "/api/auth"
    async with httpx.AsyncClient(base_url=origin, headers=headers) as browser:
        async with serve_fixture(tmp_path, "host.log", start):
            _ = await get_when(browser, f"{auth}/check", lambda r: r.status_code == 200)
            login = await browser.post(
                f"{auth}/login", headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"}
            )
            assert login.status_code == 200
            cookie = login.headers["set-cookie"].split(";", 1)[0]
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


async def test_host_records_each_start_and_how_it_stopped_in_host_db(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    host_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, host_port)
    for quiesce in (False, True):
        async with (
            serve_fixture(
                home, "host.log", partial(start_host, home, config, browser_port=gateway_port)
            ) as host,
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{host_port}",
                headers={"Authorization": f"Bearer {HOST_TOKEN}"},
                trust_env=False,
                timeout=10,
            ) as local,
        ):
            await _until_host_local_answers(local)
            if quiesce:
                reply = await local.post(_QUIESCE, json={"timeout_s": 5})
                assert reply.json()["quiescing"] is True
            host.terminate()
            assert await asyncio.wait_for(host.wait(), timeout=30) == 0

    with read_transaction(home / "state" / "host.db", timeout_s=2) as conn:
        assert conn.execute(
            "SELECT stop_reason, stopped_at = heartbeat_at FROM host_lifecycle ORDER BY started_at"
        ).fetchall() == [("signal", 1), ("quiesced", 1)]
        assert conn.execute("SELECT count(DISTINCT pid) FROM host_lifecycle").fetchone() == (2,)


_QUIESCE = "/host-local/quiesce"


async def _until_host_local_answers(local: httpx.AsyncClient) -> None:
    async with asyncio.timeout(30):
        while True:
            with suppress(httpx.ConnectError):
                if (await local.post(_QUIESCE, json={"status_only": True})).is_success:
                    return
            await asyncio.sleep(0.05)
