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
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import AGENT, OTHER_AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from tests.integration.browser_http.node_fixture import (
    GATEWAY_TOKEN,
    get_when,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
    user_key,
)

from .node_user_fixture import configure_user_relay
from .test_node_user_relay_process import (
    seed_prior_chat,
    timeline_rows,
)

_TARGET = f"/api/agents/{AGENT}"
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
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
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
        _ = await get_when(client, f"{_TARGET}/timeline?order=desc", _timeline_completed)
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
        assert first.is_success and retry.json() == first.json()
        await _assert_question_scope(client, database)
        receipt = await get_when(
            client,
            f"{_TARGET}/timeline?order=desc",
            lambda r: _timeline_completed(r, input_contains="Skipped by the user."),
        )
        assert receipt.json()["entries"][0]["input_source"] == "other"
        assert receipt.json()["entries"][0]["input_origin"] == "system"
        assert "Skipped by the user." in receipt.json()["entries"][0]["input"]
        assert "Test note" in receipt.json()["entries"][0]["input"]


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
        timeline = f"{_TARGET}/timeline?order=desc"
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


_TIMELINE = f"{_TARGET}/timeline?order=desc"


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


def _switch_to_codex(target: Path, host: Path, newest: int) -> None:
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
                "SELECT inbox_operation_id FROM host_inbox WHERE id = ?", (newest,)
            ).fetchone
        )
    assert isinstance(key, tuple)
    (operation,) = TypeAdapter(tuple[str]).validate_python(key)
    result = _codex_fixture_head(directory, operation)
    with AGENT_DB.write(database, darwin=False, timeout_s=3) as conn:
        old = TypeAdapter(tuple[str]).validate_python(
            object_of(
                conn.execute(
                    "SELECT turn_key FROM host_projected_turn_inputs WHERE inbox_id = ?", (newest,)
                ).fetchone
            )
        )[0]
        canonical = result_turn_key(result)
        _ = conn.execute("PRAGMA defer_foreign_keys = ON")
        updated = conn.execute(
            "UPDATE host_projected_turns SET result_json = ?, turn_key = ? "
            "WHERE publication_id IS NULL AND turn_key = ?",
            (result.model_dump_json(), canonical, old),
        )
        assert updated.rowcount == 1
        _ = conn.execute(
            "UPDATE host_projected_turn_inputs SET turn_key = ? WHERE turn_key = ?",
            (canonical, old),
        )
        _ = conn.execute(
            "UPDATE host_projected_work_steps SET turn_key = ? WHERE turn_key = ?", (canonical, old)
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
            published, hidden = await _completed_quote_pair(client)
        if interrupt == "compact":
            _compact_prior_reply(target)
        else:
            assert type(hidden) is int
            _switch_to_codex(target, host, hidden)

        async with serve_fixture(target, "cold.log", partial(start_host, target, host)):
            await _assert_quote_with_unavailable_body(client, published, hidden, interrupt)


async def _assert_quote_with_unavailable_body(
    client: httpx.AsyncClient, published: JsonValue, hidden: JsonValue, interrupt: str
) -> None:
    page = await get_when(client, _TIMELINE, lambda reply: reply.is_success)
    public_row = next(row for row in timeline_rows(page) if row["inbox_id"] == published)
    assert public_row["reply_unavailable"] is True and public_row["reply"] is None
    if interrupt == "harness_switch":
        roster = await client.get("/api/chat/live/agents")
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
