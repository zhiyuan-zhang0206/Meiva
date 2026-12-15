import json
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import AGENT, OTHER_AGENT
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    get_when,
    operator_key,
    serve_fixture,
    start_gateway,
    start_owner,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerTurnResult
from services.agent_runner.agent_host.invocation.provider.codex_record import prove_codex_owner_turn

from .node_operator_fixture import configure_operator_relay
from .test_node_operator_relay_process import (
    seed_prior_chat,
    timeline_rows,
)

_TARGET = f"/api/node/agents/{AGENT}"
_GENERATION = {"generation": "0"}
_HISTORY = "7" * 64
_OBJECT = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])


def _open(response: httpx.Response) -> list[dict[str, JsonValue]]:
    return _ROWS.validate_python(_OBJECT.validate_json(response.content)["open"])


def _timeline_completed(response: httpx.Response, *, input_contains: str | None = None) -> bool:
    if not response.is_success:
        return False
    entries = _ROWS.validate_python(_OBJECT.validate_json(response.content)["entries"])
    if not entries or entries[0]["status"] != "completed":
        return False
    return input_contains is None or input_contains in str(entries[0]["input"])


@asynccontextmanager
async def _relay_fixture(
    home: Path, port: Callable[[], int], *, prefix: bool = False
) -> AsyncGenerator[tuple[httpx.AsyncClient, Path, Path]]:
    source, target = home / "ingress", home / "owner"
    source.mkdir()
    target.mkdir()
    ingress, local, relay, peer, gateway = (port() for _ in range(5))
    origin, owner = configure_operator_relay(source, target, ingress, local, relay, peer, peer)
    config = _OBJECT.validate_json(owner.read_bytes())
    config["enable_sdk"] = True
    if prefix:
        (agent,) = _ROWS.validate_python(config["agents"])
        agent["user_delivery_mode"] = "prefix"
        config["agents"] = [agent]
    _ = owner.write_text(json.dumps(config))
    async with (
        serve_fixture(source, "ingress.log", partial(start_owner, source, origin)),
        serve_fixture(source, "gateway.log", partial(start_gateway, source, gateway, ingress)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
    ):
        yield client, target, owner


@asynccontextmanager
async def _fixture(
    home: Path, port: Callable[[], int]
) -> AsyncGenerator[tuple[httpx.AsyncClient, Path]]:
    async with (
        _relay_fixture(home, port) as (client, target, owner),
        serve_fixture(target, "owner.log", partial(start_owner, target, owner)),
    ):
        _ = await get_when(
            client, f"{_TARGET}/questions?generation=0", lambda response: response.is_success
        )
        yield client, target / "state" / "agents" / str(AGENT) / "agent.db"


async def _send(
    client: httpx.AsyncClient, key: str, content: str, *, quote: dict[str, str] | None = None
) -> httpx.Response:
    return await client.post(
        f"{_TARGET}/inbox",
        params=_GENERATION,
        json={
            "operation_key": operator_key(key),
            "content": content,
            **({"quote": quote} if quote else {}),
        },
    )


async def test_sdk_questions_answer_once_via_a_different_signed_ingress(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    async with _fixture(tmp_path.resolve(), unused_tcp_port_factory) as (client, database):
        assert (await _send(client, "ask", "fixture ask user")).is_success
        _ = await get_when(
            client, f"{_TARGET}/timeline?generation=0&order=desc", _timeline_completed
        )
        response = await get_when(
            client,
            f"{_TARGET}/questions?generation=0",
            lambda r: r.is_success and len(_open(r)) == 2,
        )
        assert [entry["title"] for entry in _open(response)] == [
            "Fixture text question",
            "Fixture choice question",
        ]
        ids = [entry["id"] for entry in _open(response)]
        route = f"{_TARGET}/questions/answers"
        wrong = await client.post(
            route,
            params=_GENERATION,
            json={
                "operation_key": operator_key("stale set"),
                "answers": {"expected_ids": ids[:1], "results": [{"id": ids[0]}]},
            },
        )
        assert wrong.status_code == 409 and wrong.json()["code"] == "questions_changed"
        assert [row["id"] for row in _open(wrong)] == ids
        sent = {
            "operation_key": operator_key("answer once"),
            "answers": {
                "expected_ids": ids,
                "results": [
                    {"id": ids[0]},
                    {"id": ids[1], "answer": {"option_ids": ["two"], "comment": "Test note"}},
                ],
            },
        }
        first = await client.post(route, params=_GENERATION, json=sent)
        retry = await client.post(route, params=_GENERATION, json=sent)
        assert first.is_success and retry.json() == first.json()
        await _assert_question_scope(client, database)
        receipt = await get_when(
            client,
            f"{_TARGET}/timeline?generation=0&order=desc",
            lambda r: _timeline_completed(r, input_contains="Skipped by the user."),
        )
        assert "Skipped by the user." in receipt.json()["entries"][0]["input"]
        assert "Test note" in receipt.json()["entries"][0]["input"]


async def _assert_question_scope(client: httpx.AsyncClient, database: Path) -> None:
    assert (await client.get(f"{_TARGET}/questions", params=_GENERATION)).json() == {"open": []}
    assert (await client.get(f"{_TARGET}/questions", params={"generation": 1})).status_code == 409
    assert (
        await client.get(f"/api/node/agents/{OTHER_AGENT}/questions", params=_GENERATION)
    ).status_code == 404
    assert (
        await client.get(
            f"{_TARGET}/questions",
            params=_GENERATION,
            headers={"Authorization": "Bearer denied"},
        )
    ).status_code == 401
    with read_transaction(database, timeout_s=3) as conn:
        outcomes = object_of(
            conn.execute(
                "SELECT group_concat(resolution, ',') FROM owner_questions ORDER BY id"
            ).fetchone
        )
        assert outcomes == ("skipped,answered,withdrawn",)
        inbox = object_of(
            conn.execute(
                "SELECT COUNT(*) FROM owner_inbox WHERE content LIKE 'Re: question%'"
            ).fetchone
        )
        assert inbox == (1,)


async def test_signed_quote_uses_prior_and_current_visible_sources(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    async with _fixture(tmp_path.resolve(), unused_tcp_port_factory) as (client, database):
        seed_prior_chat(
            database,
            [
                {
                    "id": _HISTORY,
                    "role": "assistant",
                    "content": "Read the earlier answer",
                    "created_at": "2026-12-13T00:00:00Z",
                }
            ],
        )
        quote = {
            "source_item_id": f"host-prior:{AGENT}:{_HISTORY}",
            "role": "assistant",
            "text": "earlier answer",
        }
        assert (await _send(client, "prior", "Please explain", quote=quote)).is_success
        assert (await _send(client, "prior", "Please explain", quote=quote)).is_success
        invalid = {**quote, "source_item_id": f"host-prior:{OTHER_AGENT}:{_HISTORY}"}
        refused = await _send(client, "wrong source", "Please explain", quote=invalid)
        assert refused.status_code == 409 and refused.json()["code"] == "quote_unavailable"
        timeline = f"{_TARGET}/timeline?generation=0&order=desc"
        response = await get_when(
            client,
            timeline,
            lambda r: r.is_success and timeline_rows(r)[0]["status"] == "completed",
        )
        [entry] = timeline_rows(response)
        assert entry["input"] == "Please explain" and entry["quote"] == quote
        assert "quoted material" in str(entry["reply"])
        reference = {
            "source_item_id": f"host-live:{AGENT}:0:{entry['inbox_id']}:1",
            "role": "assistant",
            "text": "Please explain",
        }
        sent = await _send(client, "current", "What next?", quote=reference)
        assert sent.is_success
        ambiguous = await _send(
            client, "current", "What next?", quote={**reference, "text": "different"}
        )
        assert ambiguous.status_code == 409


_TIMELINE = f"{_TARGET}/timeline?order=desc&generation=0"


async def _completed_quote_pair(client: httpx.AsyncClient) -> tuple[JsonValue, JsonValue]:
    public = _OBJECT.validate_json((await _send(client, "public", "render public fixture")).content)
    _ = await get_when(
        client,
        _TIMELINE,
        lambda response: _timeline_completed(response, input_contains="render public fixture"),
    )
    hidden = _OBJECT.validate_json(
        (await _send(client, "private", "render private fixture")).content
    )
    ids = (public["inbox_id"], hidden["inbox_id"])

    def completed(response: httpx.Response) -> bool:
        return (
            response.is_success
            and sum(
                row["inbox_id"] in ids and row["status"] == "completed"
                for row in timeline_rows(response)
            )
            == 2
        )

    rows = timeline_rows(await get_when(client, _TIMELINE, completed))
    assert rows[1]["reply"] == "public fixture reply" and rows[1]["publication_id"] is not None
    assert rows[0]["reply"] is None and rows[0]["publication_id"] is None
    return ids


def _codex_fixture_row(kind: str, **payload: object) -> bytes:
    return (
        json.dumps({"type": kind, "timestamp": "2026-12-12T00:00:00Z", "payload": payload}).encode()
        + b"\n"
    )


def _codex_fixture_head(home: Path, key: str) -> OwnerTurnResult:
    session, turn = str(UUID(int=1)), str(UUID(int=2))
    record = home / "sessions" / "2026" / "12" / "12" / f"rollout-quote-test-{session}.jsonl"
    record.parent.mkdir(parents=True)
    _ = record.write_bytes(
        b"".join(
            (
                _codex_fixture_row("session_meta", id=session),
                _codex_fixture_row(
                    "event_msg",
                    type="task_started",
                    turn_id=turn,
                    root_turn_id=turn,
                    turn_attribution={
                        "turn_id": turn,
                        "root_turn_id": turn,
                        "parent_turn_id": None,
                        "turn_trigger": None,
                    },
                ),
                _codex_fixture_row(
                    "event_msg",
                    type="item_completed",
                    started_at_ms=1797033600000,
                    completed_at_ms=1797033600001,
                    turn_id=turn,
                    thread_id=session,
                    item={
                        "type": "UserMessage",
                        "id": "input-1",
                        "client_id": key,
                        "content": [{"type": "text", "text": "render private fixture"}],
                    },
                ),
                _codex_fixture_row(
                    "event_msg",
                    type="item_completed",
                    turn_id=turn,
                    thread_id=session,
                    started_at_ms=1797033600001,
                    completed_at_ms=1797033600002,
                    item={
                        "type": "AgentMessage",
                        "id": "reply-1",
                        "phase": "final_answer",
                        "content": [{"type": "Text", "text": "unmarked fixture reply"}],
                    },
                ),
                _codex_fixture_row(
                    "event_msg",
                    type="task_complete",
                    turn_id=turn,
                    root_turn_id=turn,
                    last_agent_message="unmarked fixture reply",
                ),
            )
        )
    )
    proof = prove_codex_owner_turn(home, session, turn, key)
    return OwnerTurnResult(
        harness="codex",
        session_id=session,
        provider_turn_id=turn,
        evidence_ref=proof.model_dump_json(),
    )


def _switch_to_codex(target: Path, owner: Path, newest: int) -> None:
    config = _OBJECT.validate_json(owner.read_bytes())
    (agent,) = _ROWS.validate_python(config["agents"])
    agent["harness"] = "codex"
    config["agents"] = [agent]
    config["codex"] = config["claude"]
    directory = target / ".codex"
    directory.mkdir(exist_ok=True)
    database = target / "state" / "agents" / str(AGENT) / "agent.db"
    with read_transaction(database, timeout_s=3) as conn:
        key = object_of(
            conn.execute(
                "SELECT inbox_operation_id FROM owner_turns WHERE inbox_id=?", (newest,)
            ).fetchone
        )
    assert isinstance(key, tuple)
    (operation,) = TypeAdapter(tuple[str]).validate_python(key)
    result = _codex_fixture_head(directory, operation)
    with write_transaction(database, darwin=False, timeout_s=3) as conn:
        _ = conn.execute(
            "UPDATE owner_turns SET result_json=? WHERE inbox_id=? AND publication_id IS NULL",
            (result.model_dump_json(), newest),
        )
    _ = owner.write_text(json.dumps(config))


def _compact_prior_reply(target: Path) -> None:
    [record] = (target / ".claude" / "projects").glob("*/*.jsonl")
    before = record.read_bytes()
    original = b"public fixture reply"
    assert before.count(original) == 1
    _ = record.write_bytes(before.replace(original, b" " * len(original)))


async def _assert_unavailable_quote(
    client: httpx.AsyncClient, key: str, quote: dict[str, str]
) -> None:
    answer = await _send(client, key, "Continue", quote=quote)
    assert answer.status_code == 409
    assert _OBJECT.validate_json(answer.content)["code"] == "quote_unavailable"


@pytest.mark.parametrize("interrupt", ["compact", "harness_switch"])
async def test_public_quote_survives_losing_its_original_body(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
    interrupt: str,
) -> None:
    async with _relay_fixture(tmp_path.resolve(), unused_tcp_port_factory, prefix=True) as (
        client,
        target,
        owner,
    ):
        async with serve_fixture(target, "first.log", partial(start_owner, target, owner)):
            _ = await get_when(client, _TIMELINE, lambda reply: reply.is_success)
            published, hidden = await _completed_quote_pair(client)
        if interrupt == "compact":
            _compact_prior_reply(target)
        else:
            assert type(hidden) is int
            _switch_to_codex(target, owner, hidden)

        async with serve_fixture(target, "cold.log", partial(start_owner, target, owner)):
            await _assert_quote_with_unavailable_body(client, published, hidden, interrupt)


async def _assert_quote_with_unavailable_body(
    client: httpx.AsyncClient, published: JsonValue, hidden: JsonValue, interrupt: str
) -> None:
    page = await get_when(client, _TIMELINE, lambda reply: reply.is_success)
    public_row = next(row for row in timeline_rows(page) if row["inbox_id"] == published)
    assert public_row["reply_unavailable"] is True and public_row["reply"] is None
    if interrupt == "harness_switch":
        roster = await client.get("/api/node/chat/live/agents")
        [current] = _ROWS.validate_python(_OBJECT.validate_json(roster.content)["agents"])
        assert current["harness"] == "codex"
    reference = {
        "source_item_id": f"host-live:{AGENT}:0:{published}:1",
        "role": "assistant",
        "text": "public fixture",
    }
    for key, source in (
        ("hidden", f"host-live:{AGENT}:0:{hidden}:1"),
        ("other-agent", f"host-live:{OTHER_AGENT}:0:{published}:1"),
        ("other-generation", f"host-live:{AGENT}:1:{published}:1"),
        ("missing", f"host-live:{AGENT}:0:9223372036854775807:1"),
    ):
        await _assert_unavailable_quote(client, key, {**reference, "source_item_id": source})
    await _assert_unavailable_quote(client, "wrong-role", {**reference, "role": "user"})

    accepted = await _send(client, "use-published-snapshot", "Continue", quote=reference)
    assert accepted.is_success
    assert (await _send(client, "use-published-snapshot", "Continue", quote=reference)).is_success
    [quoted, *_] = timeline_rows(await client.get(_TIMELINE))
    assert quoted["input"] == "Continue" and quoted["quote"] == reference
