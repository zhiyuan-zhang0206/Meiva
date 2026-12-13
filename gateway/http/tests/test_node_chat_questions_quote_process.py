import json
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import httpx
from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import AGENT, OTHER_AGENT
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    get_when,
    operator_key,
    serve_fixture,
    start_gateway,
    start_owner,
)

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


@asynccontextmanager
async def _fixture(
    home: Path, port: Callable[[], int]
) -> AsyncGenerator[tuple[httpx.AsyncClient, Path]]:
    source, target = home / "ingress", home / "owner"
    source.mkdir()
    target.mkdir()
    ingress, local, relay, peer, gateway = (port() for _ in range(5))
    origin, owner = configure_operator_relay(source, target, ingress, local, relay, peer, peer)
    config = _OBJECT.validate_json(owner.read_bytes())
    config["enable_sdk"] = True
    _ = owner.write_text(json.dumps(config))
    async with (
        serve_fixture(source, "ingress.log", partial(start_owner, source, origin)),
        serve_fixture(target, "owner.log", partial(start_owner, target, owner)),
        serve_fixture(source, "gateway.log", partial(start_gateway, source, gateway, ingress)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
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
            lambda response: (
                response.is_success and response.json()["entries"][0]["status"] == "completed"
            ),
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
            "source_item_id": f"owner-prior:{AGENT}:{_HISTORY}",
            "role": "assistant",
            "text": "earlier answer",
        }
        assert (await _send(client, "prior", "Please explain", quote=quote)).is_success
        assert (await _send(client, "prior", "Please explain", quote=quote)).is_success
        invalid = {**quote, "source_item_id": f"owner-prior:{OTHER_AGENT}:{_HISTORY}"}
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
            "source_item_id": f"owner-live:{AGENT}:0:{entry['inbox_id']}:1",
            "role": "assistant",
            "text": "Please explain",
        }
        sent = await _send(client, "current", "What next?", quote=reference)
        assert sent.is_success
        ambiguous = await _send(
            client, "current", "What next?", quote={**reference, "text": "different"}
        )
        assert ambiguous.status_code == 409
