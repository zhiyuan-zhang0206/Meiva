# meiva:note
# The timeline of an agent whose CLI keeps its own record, as the page asks for it: the gateway asks the machine
# the agent lives on for a window of the record and serves what comes back. The test provides the one collaborator
# the route asks (the cluster client) and leaves the route itself untouched. A machine that cannot be reached is a
# 503, and a session with no record yet is an empty timeline.
# meiva:link docs/decisions/agents/graph/2026-11-13-timeline-read-from-the-record.md

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any, Literal
from uuid import UUID

import psycopg
import pytest
from pydantic import ValidationError
from starlette.requests import Request

from base.agents.history.runtime_locators import (
    RECORD_BODY_CAPABILITY,
    RecordBodyBatch,
    RecordBodyLocator,
    source_key,
)
from base.agents.history.timeline_item import TimelineItem
from base.api_contracts.runtime_event import RuntimeBodyState
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import create_agent
from gateway.agents.history.record_timeline import fetch_record_body_batch, record_items_of
from gateway.tests.auth.gateway_config import GatewayTestClient, gateway_test_client
from ops.cluster.rpc import ClusterOpUnreachable
from ops.rpc_schemas import RecordBodyBatchResult

# meiva:note
# The shipped default of `GatewaySettings.timeline_read_timeout_seconds` (used by callers that share
# `ScriptedRunner` without overriding the gateway config), and a distinct deadline that the tests in
# this file configure so an assertion can only pass when the read reads the config value.
DEFAULT_READ_TIMEOUT_S = 15.0
READ_TIMEOUT_S = 7.5


class ScriptedRunner:
    def __init__(
        self,
        answer: dict[str, object] | Exception,
        *,
        on_dispatch: Callable[[], None] | None = None,
        expected_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
        batch_answer: dict[str, object] | None = None,
    ) -> None:
        self.answer = answer
        self.batch_answer = batch_answer
        self.on_dispatch = on_dispatch
        self.expected_timeout_s = expected_timeout_s
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    async def dispatch_to_machine(
        self,
        db: object,
        target_machine: str,
        kind: str,
        payload: dict[str, object],
        *,
        timeout_s: float | None = None,
        retries: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        if kind == "lifecycle":
            assert str(payload["path"]).endswith("/resurrect-if-pending-work")
            return {"status": "spawned"}
        self.calls.append((target_machine, kind, payload))
        assert (timeout_s, retries) == (
            self.expected_timeout_s,
            0,
        ), "the configured deadline, never retried"
        if self.on_dispatch is not None:
            self.on_dispatch()
        if self.batch_answer is not None and kind == "harness_timeline_read":
            return self.batch_answer
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture(params=["claude_code", "antigravity"])
def record_harness(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def client(db_url: str) -> Iterator[GatewayTestClient]:
    with gateway_test_client(fields={"timeline_read_timeout_seconds": READ_TIMEOUT_S}) as value:
        yield value


def _record_agent(conn: psycopg.Connection, harness: str) -> int:
    agent = create_agent(conn)
    conn.execute(
        "INSERT INTO agents_meta (id, machine, status, harness) VALUES (%s, 'main-mini', 'idling', %s)",
        (agent, harness),
    )
    conn.commit()
    return agent


def _item(
    item_id: str, kind: Literal["inbound_chat", "agent_chat"], payload: str
) -> dict[str, Any]:
    return TimelineItem(
        item_id=item_id, kind=kind, payload=payload, created_at="2026-11-12T08:56:00+00:00"
    ).model_dump(mode="json")


def test_the_timeline_is_a_window_of_the_record_read_on_the_agents_machine(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    record_harness: str,
) -> None:
    agent = _record_agent(db_conn, record_harness)
    runner = ScriptedRunner(
        {
            "items": [_item("h413.0", "inbound_chat", "hi"), _item("h2620.0", "agent_chat", "yes")],
            "has_more": True,
            "size": 9800,
        },
        expected_timeout_s=READ_TIMEOUT_S,
    )
    client.app.state.rpc = runner

    body = client.get(f"/api/agents/{agent}/timeline").json()

    assert [item["item_id"] for item in body["items"]] == ["h413.0", "h2620.0"]
    assert (body["msg_count"], body["has_more"]) == (9800, True)
    [(machine, kind, payload)] = runner.calls
    assert (machine, kind) == ("main-mini", "harness_timeline_read")
    assert payload["agent_id"] == agent and payload["harness"] == record_harness
    assert payload["before"] is None and isinstance(payload["limit"], int)


def test_a_page_before_an_item_asks_for_the_window_that_ends_at_its_row(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    record_harness: str,
) -> None:
    agent = _record_agent(db_conn, record_harness)
    runner = ScriptedRunner(
        {"items": [_item("h100.0", "agent_chat", "old")], "has_more": False, "size": 9800},
        expected_timeout_s=READ_TIMEOUT_S,
    )
    client.app.state.rpc = runner

    body = client.get(f"/api/agents/{agent}/timeline?before=h413.0&limit=7").json()

    assert [item["item_id"] for item in body["items"]] == ["h100.0"] and not body["has_more"]
    assert runner.calls[0][2]["before"] == 413 and runner.calls[0][2]["limit"] == 7


def test_an_unreachable_machine_is_a_503_and_not_an_empty_history(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    record_harness: str,
) -> None:
    agent = _record_agent(db_conn, record_harness)
    client.app.state.rpc = ScriptedRunner(
        ClusterOpUnreachable("the machine is down"), expected_timeout_s=READ_TIMEOUT_S
    )

    response = client.get(f"/api/agents/{agent}/timeline")

    assert response.status_code == 503


def _probe(conn: psycopg.Connection, machine: str, *, online: bool) -> None:
    conn.execute(
        "INSERT INTO machine_probe (machine_name, online, consecutive_failures) VALUES (%s, %s, %s)",
        (machine, online, 0 if online else 3),
    )
    conn.commit()


def test_a_machine_the_last_probe_found_offline_is_a_503_without_dialing_it(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    record_harness: str,
) -> None:
    agent = _record_agent(db_conn, record_harness)
    _probe(db_conn, "main-mini", online=False)
    runner = ScriptedRunner({"items": [], "has_more": False, "size": 0})
    client.app.state.rpc = runner

    response = client.get(f"/api/agents/{agent}/timeline")

    assert response.status_code == 503
    assert runner.calls == []


def test_a_machine_the_last_probe_found_online_is_read_as_usual(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    record_harness: str,
) -> None:
    agent = _record_agent(db_conn, record_harness)
    _probe(db_conn, "main-mini", online=True)
    runner = ScriptedRunner(
        {"items": [], "has_more": False, "size": 0}, expected_timeout_s=READ_TIMEOUT_S
    )
    client.app.state.rpc = runner

    assert client.get(f"/api/agents/{agent}/timeline").status_code == 200
    assert len(runner.calls) == 1


def test_a_session_with_no_record_is_an_empty_timeline(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    record_harness: str,
) -> None:
    agent = _record_agent(db_conn, record_harness)
    client.app.state.rpc = ScriptedRunner(
        {"items": [], "has_more": False, "size": 0}, expected_timeout_s=READ_TIMEOUT_S
    )

    response = client.get(f"/api/agents/{agent}/timeline")

    assert response.status_code == 200
    assert response.json() == {"items": [], "msg_count": 0, "has_more": False, "current_epoch": 0}


@pytest.mark.parametrize("before", ["bogus", "12.0", "s1.cp.3.0"])
def test_a_cursor_that_is_not_an_offset_id_is_answered_like_any_harness_and_asks_nothing(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    before: str,
    record_harness: str,
) -> None:
    agent = _record_agent(db_conn, record_harness)
    runner = ScriptedRunner(
        {"items": [], "has_more": False, "size": 0}, expected_timeout_s=READ_TIMEOUT_S
    )
    client.app.state.rpc = runner

    response = client.get(f"/api/agents/{agent}/timeline?before={before}")

    assert response.status_code == 200 and response.json()["items"] == []
    assert runner.calls == []


@pytest.mark.parametrize("record_harness", ["codex", "claude_code", "antigravity"])
@pytest.mark.parametrize(
    ("returned_offset", "expected_status"), [(413, 201), (414, 422), (None, 422)]
)
def test_quote_post_requires_the_exact_record_offset(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    record_harness: str,
    returned_offset: int | None,
    expected_status: int,
) -> None:
    agent = _record_agent(db_conn, record_harness)
    items = (
        []
        if returned_offset is None
        else [
            TimelineItem(
                item_id=f"h{returned_offset}.0",
                kind="agent_chat",
                payload="rendered selected text",
                source_message_id="record-message",
                source_block_idx=0,
            ).model_dump(mode="json")
        ]
    )
    runner = ScriptedRunner(
        {
            "items": items,
            "has_more": False,
            "size": 9800,
            "anchor_applied": True,
            "anchor_item_id": f"h{returned_offset}.0" if returned_offset is not None else None,
        },
        expected_timeout_s=READ_TIMEOUT_S,
    )
    client.app.state.rpc = runner
    response = client.post(
        f"/api/agents/{agent}/messages",
        json={
            "content": "Explain this",
            "source": "user",
            "quote": {
                "source_agent_id": agent,
                "source_item_id": "h413.0",
                "source_message_id": "record-message",
                "source_block_idx": 0,
                "author": "Agent",
                "text": "selected text",
            },
        },
    )
    assert response.status_code == expected_status, response.text
    [(machine, kind, payload)] = runner.calls
    assert (machine, kind) == ("main-mini", "harness_timeline_read")
    assert payload["agent_id"] == agent
    assert payload["harness"] == record_harness
    assert payload["before"] is None
    assert payload["anchor_item_id"] == "h413.0"
    assert payload["limit"] == 2
    row = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id = %s", (agent,)
    ).fetchone()
    assert row is not None
    assert row[0] == (1 if expected_status == 201 else 0)


@pytest.mark.parametrize("harness", ["claude_code", "codex", "antigravity"])
@pytest.mark.parametrize("status", ["running", "idling", "terminated"])
def test_pending_record_activity_requires_a_running_agent(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    harness: str,
    status: str,
) -> None:
    agent = _record_agent(db_conn, harness)
    db_conn.execute("UPDATE agents_meta SET status = %s WHERE id = %s", (status, agent))
    db_conn.commit()
    item = TimelineItem(
        item_id="h413.0",
        kind="agent_code",
        payload="Bash: interrupted command",
        created_at="2026-01-01T00:00:00+00:00",
        activity_pending=True,
    ).model_dump(mode="json")
    client.app.state.rpc = ScriptedRunner(
        {"items": [item], "has_more": True, "size": 9800}, expected_timeout_s=READ_TIMEOUT_S
    )

    response = client.get(f"/api/agents/{agent}/timeline")

    assert response.status_code == 200
    body = response.json()
    [shown] = body["items"]
    assert shown["activity_pending"] is (True if status == "running" else None)
    assert (shown["item_id"], shown["payload"]) == (item["item_id"], item["payload"])
    assert (body["has_more"], body["msg_count"]) == (True, 9800)


@pytest.mark.parametrize("harness", ["claude_code", "codex", "antigravity"])
@pytest.mark.parametrize("initial, current", [("idling", "running"), ("running", "idling")])
@pytest.mark.parametrize("consumer", ["head", "older", "snapshot", "items"])
def test_record_activity_uses_status_after_the_rpc_returns(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    harness: str,
    initial: str,
    current: str,
    consumer: str,
) -> None:
    agent = _record_agent(db_conn, harness)
    db_conn.execute("UPDATE agents_meta SET status = %s WHERE id = %s", (initial, agent))
    db_conn.commit()

    def transition_during_rpc() -> None:
        db_conn.execute("UPDATE agents_meta SET status = %s WHERE id = %s", (current, agent))
        db_conn.commit()

    item = TimelineItem(
        item_id="h100.0",
        kind="agent_code",
        payload="Bash: observed tool call",
        created_at="2026-01-01T00:00:00+00:00",
        activity_pending=True,
    ).model_dump(mode="json")
    runner = ScriptedRunner(
        {"items": [item], "has_more": True, "size": 9800},
        on_dispatch=transition_during_rpc,
        expected_timeout_s=READ_TIMEOUT_S,
    )
    client.app.state.rpc = runner

    if consumer == "items":
        request = Request({"type": "http", "app": client.app})
        [projected] = asyncio.run(record_items_of(request, agent))
        shown = projected.model_dump(mode="json")
    else:
        path = {
            "head": "timeline",
            "older": "timeline?before=h413.0&limit=7",
            "snapshot": "conversation-snapshot",
        }[consumer]
        response = client.get(f"/api/agents/{agent}/{path}")
        assert response.status_code == 200
        body = response.json()
        if consumer == "snapshot":
            body = body["timeline"]
        [shown] = body["items"]
        assert (body["has_more"], body["msg_count"]) == (True, 9800)
    assert shown["activity_pending"] is (True if current == "running" else None)
    assert (shown["item_id"], shown["payload"]) == (item["item_id"], item["payload"])
    [(_, kind, payload)] = runner.calls
    assert kind == "harness_timeline_read"
    assert payload["before"] == (413 if consumer == "older" else None)
    if consumer == "older":
        assert payload["limit"] == 7


def test_quote_requires_a_reader_that_confirms_the_anchor_selector(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
) -> None:
    agent = _record_agent(db_conn, "codex")
    client.app.state.rpc = ScriptedRunner(
        {
            "items": [_item("h413.0", "agent_chat", "source")],
            "has_more": False,
            "size": 9800,
        },
        expected_timeout_s=READ_TIMEOUT_S,
    )
    response = client.post(
        f"/api/agents/{agent}/messages",
        json={
            "content": "Explain",
            "source": "user",
            "quote": {
                "source_agent_id": agent,
                "source_item_id": "h413.0",
                "author": "Agent",
                "text": "source",
            },
        },
    )
    assert response.status_code == 503, response.text
    row = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert row is not None and row[0] == 0


@pytest.mark.parametrize("mismatch", ["message", "inbound"])
def test_quote_anchor_echo_does_not_replace_stable_source_identity(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    mismatch: str,
) -> None:
    agent = _record_agent(db_conn, "codex")
    item = TimelineItem(
        item_id="h413.0",
        kind="agent_chat",
        payload="source",
        source_message_id="wrong" if mismatch == "message" else "expected",
        source_inbound_id=12 if mismatch == "inbound" else 11,
        source_block_idx=0,
    )
    client.app.state.rpc = ScriptedRunner(
        {
            "items": [item.model_dump(mode="json")],
            "has_more": False,
            "size": 9800,
            "anchor_applied": True,
            "anchor_item_id": "h413.0",
        },
        expected_timeout_s=READ_TIMEOUT_S,
    )
    response = client.post(
        f"/api/agents/{agent}/messages",
        json={
            "content": "Explain",
            "source": "user",
            "quote": {
                "source_agent_id": agent,
                "source_item_id": "h413.0",
                "author": "Agent",
                "text": "source",
                "source_message_id": "expected",
                "source_inbound_id": 11,
                "source_block_idx": 0,
            },
        },
    )
    assert response.status_code == 422, response.text
    assert "identity changed" in response.json()["detail"]
    row = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert row is not None and row[0] == 0


@pytest.mark.parametrize("status", ["running", "idling", "terminated"])
@pytest.mark.parametrize("harness", ["claude_code", "codex", "antigravity"])
@pytest.mark.parametrize("initial", ["running", "idling"])
def test_inclusive_quote_uses_canonical_activity_status(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    status: str,
    harness: str,
    initial: str,
) -> None:
    agent = _record_agent(db_conn, harness)
    db_conn.execute("UPDATE agents_meta SET status = %s WHERE id = %s", (initial, agent))
    db_conn.commit()
    item = TimelineItem(
        item_id="h413.0",
        kind="agent_code",
        payload="Bash: interrupted command",
        activity_pending=True,
    )

    def transition() -> None:
        db_conn.execute("UPDATE agents_meta SET status=%s WHERE id=%s", (status, agent))
        db_conn.commit()

    runner = ScriptedRunner(
        {
            "items": [item.model_dump(mode="json")],
            "has_more": False,
            "size": 9800,
            "anchor_applied": True,
            "anchor_item_id": "h413.0",
        },
        on_dispatch=transition,
        expected_timeout_s=READ_TIMEOUT_S,
    )
    client.app.state.rpc = runner

    response = client.post(
        f"/api/agents/{agent}/messages",
        json={
            "content": "Explain",
            "source": "user",
            "quote": {
                "source_agent_id": agent,
                "source_item_id": "h413.0",
                "author": "Agent",
                "text": "interrupted command",
            },
        },
    )

    assert response.status_code == (422 if status == "running" else 201), response.text
    [(_, _, payload)] = runner.calls
    assert payload["anchor_item_id"] == "h413.0"
    assert payload["before"] is None
    row = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id = %s", (agent,)
    ).fetchone()
    assert row is not None and row[0] == (0 if status == "running" else 1)


@pytest.mark.parametrize("support", ["old", "unsupported", "offline", "current", "unknown_reply"])
def test_runtime_body_batch_requires_an_explicit_runner_capability(
    client: GatewayTestClient, support: str
) -> None:
    agent = 43
    key = source_key(agent, "session", "entity", "reply")
    batch = RecordBodyBatch(
        wire_version=1,
        agent_id=agent,
        epoch=0,
        harness="claude_code",
        session_id="session",
        binding_id=UUID(int=1),
        binding_revision=0,
        placement_revision=0,
        record_revision="revision",
        floor=0,
        sealed_end=100,
        seal_anchor="a" * 64,
        locators=(
            RecordBodyLocator(seq="1", source_key=key, start=0, end=100, block=0, anchor="a" * 64),
        ),
    )
    capabilities: dict[str, dict[str, object] | Exception] = {
        "old": {"machine_name": "runner"},
        "unsupported": {RECORD_BODY_CAPABILITY: [2, True]},
        "offline": ClusterOpUnreachable("offline"),
        "current": {RECORD_BODY_CAPABILITY: [1]},
        "unknown_reply": {RECORD_BODY_CAPABILITY: [1]},
    }
    result = RecordBodyBatchResult.from_batch(batch, RuntimeBodyState.REVISION_PENDING)
    raw: dict[str, object] = result.model_dump(mode="json")
    if support == "unknown_reply":
        raw["wire_version"] = 2
    runner = ScriptedRunner(
        capabilities[support], expected_timeout_s=READ_TIMEOUT_S, batch_answer=raw
    )
    client.app.state.rpc = runner
    request = Request({"type": "http", "app": client.app})
    if support == "unknown_reply":
        with pytest.raises(ValidationError):
            _ = asyncio.run(
                fetch_record_body_batch(
                    request, batch, machine="runner", mode=UserDeliveryMode.NAIVE
                )
            )
    else:
        matched = asyncio.run(
            fetch_record_body_batch(request, batch, machine="runner", mode=UserDeliveryMode.NAIVE)
        )
        if support in ("old", "unsupported"):
            assert matched is None
        elif support == "offline":
            assert matched == RecordBodyBatchResult.from_batch(batch, RuntimeBodyState.OFFLINE)
        else:
            assert matched == result
    assert [kind for _, kind, _ in runner.calls] == (
        ["status_probe", "harness_timeline_read"]
        if support in ("current", "unknown_reply")
        else ["status_probe"]
    )
