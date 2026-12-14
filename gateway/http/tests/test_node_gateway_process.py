import asyncio
import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, NotRequired, TypedDict

import httpx
import pytest
from pydantic import TypeAdapter

from base.agents.inbox.owner_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    inbox_operation_id,
    request_digest,
)
from base.agents.incarnation.owner_sdk import OwnerSDKClient, OwnerSDKError
from base.api_contracts.status import LiveOwnerUsage
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
)
from base.db.sqlite.write import read_transaction, write_transaction
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    OWNER_TOKEN,
    configure_node,
    delayed_owner_roster_reply,
    get_when,
    serve_fixture,
    start_gateway,
    start_owner,
)
from gateway.http.tests.node_fixture import (
    operator_key as _node_key,
)

_AGENT_ROUTE = f"/api/node/agents/{AGENT}"


_RECEIPT = TypeAdapter(dict[str, object])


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
    request = InboundRequest(AGENT, 0, principal, key, "chat", "already committed")
    operation = inbox_operation_id(AGENT, principal, key)
    database = home / "state" / "agents" / str(AGENT) / "agent.db"
    with write_transaction(database, timeout_s=2, darwin=False) as conn:
        _ = conn.execute(
            "INSERT INTO owner_inbox (id, inbox_operation_id, principal, kind, content) "
            "VALUES (1, ?, ?, 'chat', ?)",
            (operation, principal.value, request.content),
        )
        _ = conn.execute(
            "INSERT INTO owner_inbox_receipts VALUES (?, ?, 0, ?, 1, ?)",
            (principal.value, key.value, request_digest(request), operation),
        )


async def test_gateway_gives_labeled_live_roster_its_own_owner_read_timeout(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    _ = configure_node(home, owner_port)
    labels = home / "labels.json"
    _ = labels.write_text('{"agents":[]}')
    labels.chmod(0o600)
    gateway = partial(
        start_gateway, home, gateway_port, owner_port, live_chat_labels_file=labels.name
    )
    path = "/api/node/chat/live/agents"
    async with (
        await asyncio.start_server(delayed_owner_roster_reply, "127.0.0.1", owner_port),
        serve_fixture(home, "gateway.log", gateway),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}", timeout=10, trust_env=False
        ) as client,
    ):
        _ = await get_when(client, path, lambda reply: reply.status_code == 401)
        client.headers["Authorization"] = f"Bearer {GATEWAY_TOKEN}"
        live, ordinary = await asyncio.gather(client.get(path), client.get("/api/node/agents"))
        assert live.status_code == 200
        assert _RECEIPT.validate_json(live.content) == {"agents": [], "incomplete_nodes": ["mini"]}
        assert ordinary.status_code == 503


async def test_node_operator_keyspace_preserves_receipts_and_refuses_old_keys(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, owner_port)
    owner = partial(start_owner, home, config)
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
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster_path = "/api/node/agents"
        async with serve_fixture(home, "owner.log", owner):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
        _seed_existing_operator_receipt(home)
        async with serve_fixture(home, "owner.log", owner):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            _ = await _completed(web, 1, "reply 1: already committed")

        old = "node-send-v1:8daba1af-3fef-4418-886a-cb3f3331c105"
        async with serve_fixture(home, "owner.log", owner):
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
            code, output, error = await _operator_cli(home, *operation, "--client-message-id", old)
            assert (code, output) == (1, "")
            assert "legacy operation requires reconciliation" in error
            code, output, error = await _operator_cli(home, *operation, "--new-operation")
            assert code == 0, error
            accepted = _RECEIPT.validate_json(output)
            new_key = str(accepted["operation_key"])
            assert new_key.startswith("node-send-v2:") and error.endswith(f"{new_key}\n")
            assert accepted["inserted"] is True
            _ = await _completed(web, accepted["inbox_id"], "reply 2: a distinct new operation")
            code, output, error = await _operator_cli(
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


async def test_prefix_replies_keep_only_explicit_public_text_across_owner_restart(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, owner_port, user_delivery_mode="prefix")
    owner = partial(start_owner, home, config)
    async with (
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        async with serve_fixture(home, "owner-first.log", owner):
            _ = await get_when(web, "/api/node/agents", lambda reply: reply.status_code == 200)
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
        async with serve_fixture(home, "owner-cold.log", owner):
            _ = await get_when(web, "/api/node/agents", lambda reply: reply.status_code == 200)
            assert await _completed(web, shown["inbox_id"], "public fixture reply") == public
            timeline = await web.get(f"{_AGENT_ROUTE}/timeline")
            assert timeline.status_code == 200
            assert "private fixture reply" not in timeline.text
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


_USAGE = "/api/node/status/usage?hours=0"


async def _observed_usage(web: httpx.AsyncClient, *, completed: int) -> LiveOwnerUsage:
    def observed(reply: httpx.Response) -> bool:
        if reply.status_code != 200:
            return False
        activity = LiveOwnerUsage.model_validate_json(reply.content).activity
        return activity is not None and activity.completed == completed

    reply = await get_when(web, _USAGE, observed)
    assert reply.headers["cache-control"] == "no-store"
    return LiveOwnerUsage.model_validate_json(reply.content)


async def _assert_empty_usage(web: httpx.AsyncClient) -> None:
    empty = LiveOwnerUsage.model_validate_json((await web.get(_USAGE)).content)
    assert empty.activity is None and empty.running == 0
    assert (empty.tokens, empty.cost_usd, empty.subscription_cost_usd) == (None, None, None)
    assert (await web.get(_USAGE + "&hours=1")).status_code == 400
    assert (await web.get("/api/node/status/usage?hours=2")).status_code == 400
    assert (
        await web.get(_USAGE, headers={"Authorization": f"Bearer {OWNER_TOKEN}"})
    ).status_code == 401


def _assert_usage_after_restart(one: LiveOwnerUsage, two: LiveOwnerUsage) -> None:
    assert two.activity is not None and two.activity.started == 2 and two.activity.agents == 1
    assert two.recording_since == one.recording_since


async def test_node_gateway_cold_boot_resume_and_replay(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, owner_port)
    owner = partial(start_owner, home, config)
    async with (
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster_path = "/api/node/agents"
        _ = await get_when(web, roster_path, lambda response: response.status_code == 503)
        denied = await web.get(roster_path, headers={"Authorization": f"Bearer {OWNER_TOKEN}"})
        assert denied.status_code == 401

        async with serve_fixture(home, "owner.log", owner) as first_owner:
            roster = await get_when(web, roster_path, lambda response: response.status_code == 200)
            assert _RECEIPT.validate_json(roster.content) == {
                "agents": [
                    {"agent": str(AGENT), "generation": 0, "harness": "claude_code", "node": "mini"}
                ]
            }
            await _assert_empty_usage(web)
            first = await _submit(web, "first-local", "first message")
            assert first["inserted"] is True
            first_turn = await _completed(web, first["inbox_id"], "reply 1: first message")
            assert first_turn["input"] == "first message"
            one = await _observed_usage(web, completed=1)
            assert one.activity is not None and one.activity.started == 1
            first_owner.kill()
            assert await first_owner.wait() != 0

        unavailable = await web.get(roster_path)
        assert unavailable.status_code == 503
        async with serve_fixture(home, "owner.log", owner):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            second_turn = await _replay_and_continue(web, first, first_turn)
            two = await _observed_usage(web, completed=2)
            _assert_usage_after_restart(one, two)

    first_result, second_result = first_turn["result"], second_turn["result"]
    assert first_result is not None and second_result is not None
    session = first_result["session_id"]
    assert session == second_result["session_id"]
    assert first_result["provider_turn_id"] != second_result["provider_turn_id"]
    launches = (home / "claude-config" / "launches").read_text(encoding="utf-8").splitlines()
    assert [line.split()[:2] for line in launches] == [["new", session], ["resume", session]]
    assert (home / "state" / "agents" / str(AGENT) / "agent.db").is_file()


async def _operator_cli(home: Path, *args: str) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "cli",
        "agents",
        "--node-config",
        str(home / "operator.json"),
        *args,
        env={
            "HOME": str(home),
            "PATH": os.defpath,
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "MEIVA_HOME": str(home / "absent-legacy-home"),
            "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
            "MEIVA_DB_URL": "postgresql://unused@127.0.0.1:1/unused",
            "MEIVA_REDIS_URL": "redis://127.0.0.1:1/0",
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert not (home / "absent-legacy-home").exists()
    assert process.returncode is not None
    return process.returncode, stdout.decode(), stderr.decode()


async def _operator_send(home: Path, agent: str, content: str) -> tuple[int, str, str]:
    return await _operator_cli(
        home,
        "send",
        agent,
        content,
        "--source",
        "user",
        "--client-message-id",
        _node_key("cli-operation"),
    )


async def _assert_untrusted_aliases_refused(path: Path, settings: dict[str, object]) -> None:
    code, out, error = await _operator_send(path.parent, "999", "unknown alias")
    assert (code, out) == (1, "")
    assert "absent from the verified Node directory" in error
    wrong = {**settings, "aliases": {"42": str(OTHER_AGENT)}}
    _ = path.write_text(json.dumps(wrong), encoding="utf-8")
    code, out, error = await _operator_send(path.parent, "42", "untrusted alias mapping")
    assert (code, out) == (1, "")
    assert "conflicts with the Node client configuration" in error
    _ = path.write_text(json.dumps(settings), encoding="utf-8")


async def test_operator_cli_alias_uuid_replay_and_gateway_failure(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, owner_port, legacy_aliases=True)
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    operator_file = home / "operator.json"
    operator: dict[str, object] = {
        "url": gateway_url,
        "token_file": str(home / "gateway-token"),
        "aliases": {"42": str(AGENT), "999": str(OTHER_AGENT)},
    }
    _ = operator_file.write_text(json.dumps(operator), encoding="utf-8")
    async with (
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=gateway_url,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
        ) as web,
    ):
        roster_path = "/api/node/agents"
        _ = await get_when(web, roster_path, lambda response: response.status_code == 503)
        code, out, error = await _operator_cli(home, "ls")
        assert (code, out, error) == (1, "", "meiva agents: Node gateway returned HTTP 503\n")

        async with serve_fixture(home, "owner.log", partial(start_owner, home, config)):
            _ = await get_when(web, roster_path, lambda response: response.status_code == 200)
            code, out, error = await _operator_cli(home, "ls", "--query", "42")
            assert (code, error) == (0, "")
            assert out.splitlines()[-1] == f"42\t{AGENT}\tmini\tclaude_code\t0"
            await _assert_untrusted_aliases_refused(operator_file, operator)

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
            code, out, error = await _operator_cli(home, "timeline", "42", "--limit", "1")
            assert (code, error) == (0, "")
            assert _PAGE.validate_json(out) == {"entries": [first], "next_after_id": None}
            code, out, error = await _operator_cli(
                home, "timeline", str(AGENT), "--after-id", str(first["inbox_id"])
            )
            assert (code, error) == (0, "")
            assert _PAGE.validate_json(out) == {"entries": [], "next_after_id": None}

    code, out, error = await _operator_cli(home, "ls")
    assert (code, out, error) == (1, "", "meiva agents: Node gateway is unreachable\n")


async def test_node_gateway_works_with_peer_interface_absent(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port, peer_port = (unused_tcp_port_factory() for _ in range(3))
    config = configure_node(home, owner_port)
    node = _RECEIPT.validate_json(config.read_bytes())
    key_path = home / "peer-key"
    _ = key_path.write_text(KEYS["mini"].private_bytes_raw().hex(), encoding="ascii")
    key_path.chmod(0o600)
    node["peer"] = {
        "host": "192.0.2.23",
        "protected_peer_network": "192.0.2.0/24",
        "port": peer_port,
        "node_key_file": str(key_path),
        "endpoints": {},
    }
    _ = config.write_text(json.dumps(node), encoding="utf-8")
    async with (
        serve_fixture(home, "owner.log", partial(start_owner, home, config)),
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        _ = await get_when(web, "/api/node/agents", lambda response: response.status_code == 200)
        accepted = await _submit(web, "local-without-peer", "local without peer")
        _ = await _completed(web, accepted["inbox_id"], "reply 1: local without peer")

    assert "Peer listener is waiting for its configured interface" in (
        home / "owner.log"
    ).read_text(encoding="utf-8")


async def test_owner_shutdown_drains_active_turn_without_picking_up_queued_input(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, owner_port)
    provider = home / "claude-config"
    async with (
        serve_fixture(home, "owner.log", partial(start_owner, home, config)) as owner,
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        roster = "/api/node/agents"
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
        owner.terminate()
        _ = await get_when(web, roster, lambda reply: reply.status_code == 503)
        assert owner.returncode is None
        (project / "release-stream-fixture").touch()
        assert await asyncio.wait_for(owner.wait(), timeout=10) == 0

    database = home / "state" / "agents" / str(AGENT) / "agent.db"
    with read_transaction(database, timeout_s=2) as conn:
        states = conn.execute("SELECT inbox_id, status FROM owner_turns ORDER BY inbox_id")
        assert states.fetchall() == [(first["inbox_id"], "completed")]
        assert conn.execute(
            "SELECT COUNT(*) FROM owner_inbox WHERE id = ?", (queued["inbox_id"],)
        ).fetchone() == (1,)
    assert len((provider / "launches").read_text(encoding="utf-8").splitlines()) == 1


async def test_stopping_a_claimed_turn_over_http_survives_cold_boot(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, owner_port)
    owner = partial(start_owner, home, config)
    provider = home / "claude-config"
    timeline = f"{_AGENT_ROUTE}/timeline"
    roster = "/api/node/agents"
    async with (
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        async with serve_fixture(home, "owner.log", owner):
            _ = await get_when(web, roster, lambda reply: reply.status_code == 200)
            first = await _submit(web, "active-for-cancel", "wait")
            queued = await _submit(web, "queued-after-cancel", "next")
            stop = f"{_AGENT_ROUTE}/turns/{first['inbox_id']}/cancel"
            queued_stop = f"{_AGENT_ROUTE}/turns/{queued['inbox_id']}/cancel"
            _ = await get_when(
                web,
                timeline,
                lambda reply: (
                    reply.status_code == 200
                    and any(file.stat().st_size for file in provider.glob("projects/*/*.jsonl"))
                ),
            )
            running = LiveOwnerUsage.model_validate_json((await web.get(_USAGE)).content)
            assert (
                running.running == 1
                and running.activity is not None
                and running.activity.started == 1
            )
            assert (await web.post(queued_stop, json={"generation": 0})).status_code == 404
            assert (await web.post(stop, json={"generation": 1})).status_code == 409
            unauthorized = await web.post(
                stop, json={"generation": 0}, headers={"Authorization": f"Bearer {OWNER_TOKEN}"}
            )
            assert unauthorized.status_code == 401
            requested = await web.post(stop, json={"generation": 0})
            assert requested.status_code == 200
            assert _RECEIPT.validate_json(requested.content) == {
                "agent": str(AGENT),
                "inbox_id_decimal": str(first["inbox_id"]),
                "generation": 0,
                "status": "running",
                "cancel_requested": True,
            }

            def settled(reply: httpx.Response) -> bool:
                return reply.status_code == 200 and any(
                    item["status"] == "reconciliation_required" and item.get("cancel_requested")
                    for item in _PAGE.validate_json(reply.content)["entries"]
                )

            _ = await get_when(web, timeline, settled)
            _ = await get_when(
                web,
                _USAGE,
                lambda r: r.status_code == 200 and b'"reconciliation_required":1' in r.content,
            )

        async with serve_fixture(home, "owner.log", owner):
            _ = await get_when(web, roster, lambda reply: reply.status_code == 200)
            replay = await web.post(stop, json={"generation": 0})
            assert replay.status_code == 200
            result = _RECEIPT.validate_json(replay.content)
            assert (
                result["cancel_requested"] is True and result["status"] == "reconciliation_required"
            )
            page = _PAGE.validate_json((await web.get(timeline)).content)
            assert [row["status"] for row in page["entries"]] == [
                "reconciliation_required",
                "received",
            ]

    assert len((provider / "launches").read_text(encoding="utf-8").splitlines()) == 1


async def test_harness_tool_sdk_uses_the_local_agent_authority(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    with TemporaryDirectory(prefix="mh-sdk.", dir="/tmp") as directory:
        await _probe_harness_sdk(Path(directory).resolve(), unused_tcp_port_factory)


async def _probe_harness_sdk(home: Path, unused_tcp_port_factory: Callable[[], int]) -> None:
    owner_port, gateway_port, peer_port = (unused_tcp_port_factory() for _ in range(3))
    config = configure_node(home, owner_port, sdk_peer_port=peer_port, legacy_aliases=True)
    async with (
        serve_fixture(home, "owner.log", partial(start_owner, home, config)),
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as web,
    ):
        _ = await get_when(web, "/api/node/agents", lambda reply: reply.status_code == 200)
        unmanaged = OwnerSDKClient(home / "run" / "owner-sdk.sock")
        with pytest.raises(OwnerSDKError, match="unauthorized"):
            _ = await asyncio.to_thread(unmanaged.identity)

        first = await _submit(web, "call-node-sdk", f"sdk send to 43:{OTHER_AGENT}")
        _ = await _completed(web, first["inbox_id"], str(AGENT))
        timeline = f"/api/node/agents/{OTHER_AGENT}/timeline"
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
                "SELECT principal, operation_key FROM owner_inbox_receipts"
            ).fetchall() == [
                (f"agent:{AGENT}", "fixture-sdk-send"),
            ]
            assert conn.execute("SELECT content FROM owner_inbox").fetchall() == [
                ("hello through SDK",)
            ]


async def test_browser_session_survives_gateway_restart_and_logout_is_durable(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    gateway_port, owner_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    origin = f"http://127.0.0.1:{gateway_port}"
    _ = configure_node(tmp_path, owner_port)
    start = partial(start_gateway, tmp_path, gateway_port, owner_port, browser_origin=origin)
    headers = {"X-Meiva-Browser-Origin": origin, "Origin": origin}
    auth = "/api/node/auth"
    async with httpx.AsyncClient(base_url=origin, headers=headers) as browser:
        async with serve_fixture(tmp_path, "gateway.log", start):
            _ = await get_when(
                browser, f"{auth}/check", lambda response: response.status_code == 200
            )
            login = await browser.post(
                f"{auth}/login", headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"}
            )
            assert login.status_code == 200
            cookie = login.headers["set-cookie"].split(";", 1)[0]

        async with serve_fixture(tmp_path, "gateway.log", start):
            check = await get_when(
                browser, f"{auth}/check", lambda response: response.status_code == 200
            )
            assert check.json() == {"authenticated": True}
            rejected = await browser.post(
                f"{auth}/logout", headers={"Origin": "https://other.test"}
            )
            assert rejected.status_code == 403
            assert (await browser.get(f"{auth}/check")).json() == {"authenticated": True}
            assert (await browser.post(f"{auth}/logout")).status_code == 200

        async with serve_fixture(tmp_path, "gateway.log", start):
            browser.headers["Cookie"] = cookie
            check = await get_when(
                browser, f"{auth}/check", lambda response: response.status_code == 200
            )
            assert check.json() == {"authenticated": False}
