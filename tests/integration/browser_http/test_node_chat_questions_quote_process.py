import json
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    result_turn_key,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_payload_visibility
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    agent_list_when,
    get_when,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
    user_key,
)

from .node_user_fixture import configure_user_relay

_TARGET = f"/api/agents/{AGENT}"
_TIMELINE = f"{_TARGET}/timeline?limit=50"
_HISTORY = "7" * 64
_OBJECT = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])


def timeline_items(response: httpx.Response) -> list[dict[str, JsonValue]]:
    assert response.status_code == 200, response.text
    return _ROWS.validate_python(_OBJECT.validate_json(response.content)["items"])


def _open(response: httpx.Response) -> list[dict[str, JsonValue]]:
    return _ROWS.validate_python(_OBJECT.validate_json(response.content)["open"])


def _timeline_completed(response: httpx.Response, *, input_contains: str | None = None) -> bool:
    if not response.is_success:
        return False
    items = timeline_items(response)
    if not items:
        return False
    if input_contains is not None:
        return any(
            item["status"] == "completed" and input_contains in str(item["payload"])
            for item in items
        )
    return any(
        item["kind"] == "assistant_message" and item["status"] == "completed" for item in items
    )


def _seed_prior_item(database: Path, item_id: str, payload: str) -> None:
    with AGENT_DB.write(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "INSERT INTO timeline_items "
            "(seq, rev, item_id, kind, status, show_timestamp, payload, "
            "body_state, created_at, meta_json) "
            "VALUES (1, 1, ?, 'assistant_message', 'completed', 1, ?, 'available', ?, '{\"reply_mode\":\"naive\"}')",
            (item_id, payload, "2026-12-13T00:00:00+00:00"),
        )
        _ = conn.execute(
            "INSERT INTO timeline_meta (singleton, rev) VALUES (1, 1) "
            "ON CONFLICT(singleton) DO UPDATE SET rev = MAX(timeline_meta.rev, 1)"
        )


@asynccontextmanager
async def _relay_fixture(
    home: Path, port: Callable[[], int]
) -> AsyncGenerator[tuple[httpx.AsyncClient, Path, Path]]:
    source, target = home / "ingress", home / "host"
    source.mkdir()
    target.mkdir()
    ingress, local, relay, peer, gateway = (port() for _ in range(5))
    origin, host = configure_user_relay(source, target, ingress, local, relay, peer, peer)
    config = _OBJECT.validate_json(host.read_bytes())
    config["enable_sdk"] = True
    save_node_config(target, host, config)
    async with (
        serve_fixture(
            source, "ingress.log", partial(start_host, source, origin, browser_port=gateway)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway}",
            trust_env=False,
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
        ) as client,
    ):
        yield client, target, host


@asynccontextmanager
async def _fixture(
    home: Path, port: Callable[[], int]
) -> AsyncGenerator[tuple[httpx.AsyncClient, Path]]:
    async with (
        _relay_fixture(home, port) as (client, target, host),
        serve_fixture(target, "host.log", partial(start_host, target, host)),
    ):
        _ = await get_when(client, f"{_TARGET}/questions", lambda response: response.is_success)
        yield client, target / "state" / "agents" / str(AGENT) / "agent.db"


async def _send(
    client: httpx.AsyncClient, key: str, content: str, *, quote: dict[str, str] | None = None
) -> httpx.Response:
    return await client.post(
        f"{_TARGET}/inbox",
        json={
            "operation_key": user_key(key),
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
        _ = await get_when(client, _TIMELINE, _timeline_completed)
        response = await get_when(
            client,
            f"{_TARGET}/questions",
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
            json={
                "operation_key": user_key("stale set"),
                "answers": {"expected_ids": ids[:1], "results": [{"id": ids[0]}]},
            },
        )
        assert wrong.status_code == 409 and wrong.json()["code"] == "questions_changed"
        assert [row["id"] for row in _open(wrong)] == ids
        sent = {
            "operation_key": user_key("answer once"),
            "answers": {
                "expected_ids": ids,
                "results": [
                    {"id": ids[0]},
                    {"id": ids[1], "answer": {"option_ids": ["two"], "comment": "Test note"}},
                ],
            },
        }
        first = await client.post(route, json=sent)
        retry = await client.post(route, json=sent)
        # `applied` is where the Host's Agent list stands now, so a retry may name a later place.
        assert (
            first.is_success and retry.json() | {"applied": first.json()["applied"]} == first.json()
        )
        await _assert_question_scope(client, database)
        receipt = await get_when(
            client,
            _TIMELINE,
            lambda r: _timeline_completed(r, input_contains="Skipped by the user."),
        )
        note = next(
            item
            for item in timeline_items(receipt)
            if "Skipped by the user." in str(item["payload"])
        )
        assert note["kind"] == "system_note"
        assert note["note_type"] == "question_answer"
        assert "Test note" in str(note["payload"])


async def _assert_question_scope(client: httpx.AsyncClient, database: Path) -> None:
    assert (await client.get(f"{_TARGET}/questions")).json() == {"open": []}
    assert (await client.get(f"/api/agents/{OTHER_AGENT}/questions")).status_code == 404
    assert (
        await client.get(
            f"{_TARGET}/questions",
            headers={"Authorization": "Bearer denied"},
        )
    ).status_code == 401
    with AGENT_DB.read(database, timeout_s=3) as conn:
        outcomes = object_of(
            conn.execute(
                "SELECT group_concat(resolution, ',') FROM host_questions ORDER BY id"
            ).fetchone
        )
        assert outcomes == ("skipped,answered,withdrawn",)
        inbox = object_of(
            conn.execute(
                "SELECT COUNT(*) FROM host_inbox WHERE content LIKE 'Re: question%'"
            ).fetchone
        )
        assert inbox == (1,)


async def test_signed_quote_uses_prior_and_current_visible_sources(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    async with _fixture(tmp_path.resolve(), unused_tcp_port_factory) as (client, database):
        prior_id = f"prior:{_HISTORY}"
        _seed_prior_item(database, prior_id, "Read the earlier answer")
        quote = {
            "source_item_id": prior_id,
            "role": "assistant",
            "text": "earlier answer",
        }
        assert (await _send(client, "prior", "Please explain", quote=quote)).is_success
        assert (await _send(client, "prior", "Please explain", quote=quote)).is_success
        invalid = {**quote, "source_item_id": f"prior:{OTHER_AGENT}:{_HISTORY}"}
        refused = await _send(client, "wrong source", "Please explain", quote=invalid)
        assert refused.status_code == 409 and refused.json()["code"] == "quote_unavailable"
        response = await get_when(
            client,
            _TIMELINE,
            lambda r: (
                r.is_success
                and any(
                    item["kind"] == "assistant_message"
                    and "quoted material" in str(item["payload"])
                    for item in timeline_items(r)
                )
            ),
        )
        items = timeline_items(response)
        user_item = _find_item(items, payload="Please explain")
        assert _OBJECT.validate_python(user_item["meta"])["quote"] == quote
        reply_item = _find_reply(items, contains="quoted material")
        reference = {
            "source_item_id": str(reply_item["item_id"]),
            "role": "assistant",
            "text": "quoted material",
        }
        sent = await _send(client, "current", "What next?", quote=reference)
        assert sent.is_success
        ambiguous = await _send(
            client, "current", "What next?", quote={**reference, "text": "different"}
        )
        assert ambiguous.status_code == 409


async def _completed_quote_pair(client: httpx.AsyncClient) -> tuple[str, str]:
    public = _OBJECT.validate_json((await _send(client, "public", "render public fixture")).content)
    _ = await get_when(
        client,
        _TIMELINE,
        lambda response: (
            response.is_success
            and _has_public_reply(timeline_items(response), "public fixture reply")
        ),
    )
    hidden = _OBJECT.validate_json(
        (await _send(client, "private", "render private fixture")).content
    )
    hidden_inbox = hidden["inbox_id"]
    _ = public
    response = await get_when(
        client,
        _TIMELINE,
        lambda r: (
            r.is_success
            and _has_item(timeline_items(r), "private fixture reply", user_facing=False)
        ),
    )
    items = timeline_items(response)
    public_item = _find_reply(items, equals="public fixture reply", user_facing=True)
    hidden_item = _find_item(items, payload="private fixture reply", user_facing=False)
    assert isinstance(hidden_inbox, int)
    return str(public_item["item_id"]), str(hidden_item["item_id"])


def _codex_fixture_row(kind: str, **payload: object) -> bytes:
    return (
        json.dumps({"type": kind, "timestamp": "2026-12-12T00:00:00Z", "payload": payload}).encode()
        + b"\n"
    )


def _codex_fixture_head(home: Path, key: str) -> ProjectedTurnResult:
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
    scan = scan_external_record(
        ExternalRecordSource("codex", home, home),
        session,
        (key,),
        now=datetime(2026, 12, 12, tzinfo=UTC),
    )
    (observed,) = scan.turns
    assert not scan.gaps and observed.input_keys == (key,)
    return observed.result


def _switch_to_codex(target: Path, host: Path) -> None:
    config = read_node_document(target, host)
    (agent,) = _ROWS.validate_python(config["agents"])
    agent["harness"] = "codex"
    config["agents"] = [agent]
    config["codex"] = config["claude"]
    directory = target / ".codex"
    directory.mkdir(exist_ok=True)
    database = target / "state" / "agents" / str(AGENT) / "agent.db"
    with AGENT_DB.read(database, timeout_s=3) as conn:
        key = object_of(
            conn.execute(
                "SELECT inbox_operation_id FROM host_inbox WHERE content = 'render private fixture'"
            ).fetchone
        )
        newest = object_of(
            conn.execute(
                "SELECT id FROM host_inbox WHERE content = 'render private fixture'"
            ).fetchone
        )
    assert isinstance(key, tuple) and isinstance(newest, tuple)
    (operation,) = TypeAdapter(tuple[str]).validate_python(key)
    (newest_id,) = TypeAdapter(tuple[int]).validate_python(newest)
    result = _codex_fixture_head(directory, operation)
    with AGENT_DB.write(database, darwin=False, timeout_s=3) as conn:
        old = TypeAdapter(tuple[str]).validate_python(
            object_of(
                conn.execute(
                    "SELECT turn_key FROM host_projected_turn_inputs WHERE inbox_id = ?",
                    (newest_id,),
                ).fetchone
            )
        )[0]
        canonical = result_turn_key(result)
        _ = conn.execute("PRAGMA defer_foreign_keys = ON")
        updated = conn.execute(
            "UPDATE host_projected_turns SET result_json = ?, turn_key = ? "
            "WHERE reply_item_id IS NULL AND turn_key = ?",
            (result.model_dump_json(), canonical, old),
        )
        assert updated.rowcount == 1
        _ = conn.execute(
            "UPDATE host_projected_turn_inputs SET turn_key = ? WHERE turn_key = ?",
            (canonical, old),
        )
    save_node_config(target, host, config)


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
    async with _relay_fixture(tmp_path.resolve(), unused_tcp_port_factory) as (
        client,
        target,
        host,
    ):
        async with serve_fixture(target, "first.log", partial(start_host, target, host)):
            _ = await get_when(client, _TIMELINE, lambda reply: reply.is_success)
            published_id, hidden_id = await _completed_quote_pair(client)
        if interrupt == "compact":
            _compact_prior_reply(target)
        else:
            _switch_to_codex(target, host)

        async with serve_fixture(target, "cold.log", partial(start_host, target, host)):
            await _assert_quote_after_interrupt(client, published_id, hidden_id, interrupt)


async def _assert_quote_after_interrupt(
    client: httpx.AsyncClient, published_id: str, hidden_id: str, interrupt: str
) -> None:
    page = await get_when(client, _TIMELINE, lambda reply: reply.is_success)
    public_row = next(row for row in timeline_items(page) if row["item_id"] == published_id)
    assert public_row["body_state"] == "available"
    assert public_row["payload"] == "MEIVA_DISPLAY_TO_USER\npublic fixture reply"
    assert _vis(public_row) == ("public fixture reply", True)
    if interrupt == "harness_switch":
        roster = await agent_list_when(
            client, lambda reply: bool(_OBJECT.validate_json(reply.content)["agents"])
        )
        [current] = _ROWS.validate_python(_OBJECT.validate_json(roster.content)["agents"])
        assert current["harness"] == "codex"
    reference = {
        "source_item_id": published_id,
        "role": "assistant",
        "text": "public fixture",
    }
    for key, source in (
        ("hidden", hidden_id),
        ("missing", "missing-item-id"),
    ):
        await _assert_unavailable_quote(client, key, {**reference, "source_item_id": source})
    await _assert_unavailable_quote(client, "wrong-role", {**reference, "role": "user"})

    accepted = await _send(client, "use-published-snapshot", "Continue", quote=reference)
    assert accepted.is_success
    assert (await _send(client, "use-published-snapshot", "Continue", quote=reference)).is_success
    items = timeline_items(await client.get(_TIMELINE))
    quoted = next(item for item in items if item["payload"] == "Continue")
    assert _OBJECT.validate_python(quoted["meta"])["quote"] == reference


def _vis(item: dict[str, JsonValue]) -> tuple[str, bool]:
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


def _find_item(
    items: list[dict[str, JsonValue]], *, payload: str, user_facing: bool | None = None
) -> dict[str, JsonValue]:
    return next(
        item
        for item in items
        if _vis(item)[0] == payload and (user_facing is None or _vis(item)[1] is user_facing)
    )


def _find_reply(
    items: list[dict[str, JsonValue]],
    *,
    contains: str | None = None,
    equals: str | None = None,
    user_facing: bool | None = None,
) -> dict[str, JsonValue]:
    return next(
        item
        for item in items
        if item["kind"] == "assistant_message"
        and (user_facing is None or _vis(item)[1] is user_facing)
        and (contains is None or contains in _vis(item)[0])
        and (equals is None or _vis(item)[0] == equals)
    )


def _has_public_reply(items: list[dict[str, JsonValue]], text: str) -> bool:
    return any(
        item["kind"] == "assistant_message" and _vis(item)[1] is True and _vis(item)[0] == text
        for item in items
    )


def _has_item(items: list[dict[str, JsonValue]], payload: str, *, user_facing: bool) -> bool:
    return any(_vis(item)[0] == payload and _vis(item)[1] is user_facing for item in items)
