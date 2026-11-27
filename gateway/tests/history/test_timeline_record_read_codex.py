# meiva:note
# The timeline of a Codex agent, as the page asks for it: the same window of the rollout read on the agent's machine
# that a Claude agent gets (`test_timeline_record_read.py` states the rules; here only what is Codex's): the operation
# names the harness, an unreachable machine is a 503, and a thread with no rollout yet is an empty timeline.
# meiva:link docs/decisions/agents/graph/2026-11-13-timeline-read-from-the-record.md

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest
import zstandard
from psycopg_pool import ConnectionPool

from base.agents.history.timeline_item import TimelineItem
from base.agents.history.transcript_timeline import record_identity
from base.db import create_agent
from base.lm.harness.antigravity.transcript.input_store import (
    MAX_SCAN_BYTES,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.paths import harness_sessions_dir
from gateway.agents.history.timeline import TimelineResponse
from gateway.tests.auth.gateway_config import GatewayTestClient, gateway_test_client
from gateway.tests.history.test_timeline_record_read import (
    DEFAULT_READ_TIMEOUT_S,
    READ_TIMEOUT_S,
    ScriptedRunner,
)
from ops.cluster.rpc import ClusterOpFailed, ClusterOpUnreachable
from ops.harness_timeline import read_harness_timeline
from ops.rpc_schemas import HarnessTimelineReadRequest


@pytest.fixture
def client(db_url: str) -> Iterator[GatewayTestClient]:
    with gateway_test_client(fields={"timeline_read_timeout_seconds": READ_TIMEOUT_S}) as value:
        yield value


def _codex_agent(conn: psycopg.Connection) -> int:
    agent = create_agent(conn)
    _ = conn.execute(
        "INSERT INTO agents_meta (id, machine, status, harness) VALUES (%s, 'main-mini', 'idling', 'codex')",
        (agent,),
    )
    conn.commit()
    return agent


def test_the_window_is_read_on_the_agents_machine_under_the_codex_harness(
    client: GatewayTestClient, db_conn: psycopg.Connection
) -> None:
    agent = _codex_agent(db_conn)
    item = TimelineItem(
        item_id="h4360.0",
        kind="inbound_chat",
        payload="hi",
        created_at="2026-11-12T19:45:25+00:00",
    ).model_dump(mode="json")
    runner = ScriptedRunner(
        {"items": [item], "has_more": False, "size": 68233}, expected_timeout_s=READ_TIMEOUT_S
    )
    client.app.state.rpc = runner

    body = TimelineResponse.model_validate_json(client.get(f"/api/agents/{agent}/timeline").text)

    assert [i.item_id for i in body.items] == ["h4360.0"] and body.msg_count == 68233
    [(machine, kind, payload)] = runner.calls
    assert (machine, kind, payload["harness"]) == ("main-mini", "harness_timeline_read", "codex")


def test_an_unreachable_machine_is_a_503_and_not_an_empty_history(
    client: GatewayTestClient, db_conn: psycopg.Connection
) -> None:
    agent = _codex_agent(db_conn)
    client.app.state.rpc = ScriptedRunner(
        ClusterOpUnreachable("the machine is down"), expected_timeout_s=READ_TIMEOUT_S
    )

    assert client.get(f"/api/agents/{agent}/timeline").status_code == 503


def test_a_thread_with_no_rollout_is_an_empty_timeline(
    client: GatewayTestClient, db_conn: psycopg.Connection
) -> None:
    agent = _codex_agent(db_conn)
    client.app.state.rpc = ScriptedRunner(
        {"items": [], "has_more": False, "size": 0}, expected_timeout_s=READ_TIMEOUT_S
    )

    response = client.get(f"/api/agents/{agent}/timeline")

    assert response.status_code == 200
    assert response.json() == {"items": [], "msg_count": 0, "has_more": False, "current_epoch": 0}


class RecordOperationRunner:
    def __init__(
        self,
        home: Path,
        environ: dict[str, str],
        pool: ConnectionPool,
        *,
        on_dispatch: Callable[[], None] | None = None,
        expected_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
    ) -> None:
        self.home, self.environ, self.pool = home, environ, pool
        self.on_dispatch = on_dispatch
        self.expected_timeout_s = expected_timeout_s
        self.raw_pending = False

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
        assert target_machine == "main-mini" and kind == "harness_timeline_read"
        assert (timeout_s, retries) == (self.expected_timeout_s, 0)
        result = await asyncio.to_thread(
            read_harness_timeline,
            HarnessTimelineReadRequest.model_validate(payload),
            home=self.home,
            environ=self.environ,
            pool=self.pool,
            unread=UnreadRows(),
        )
        self.raw_pending = any(item.activity_pending for item in result.items)
        if self.on_dispatch is not None:
            self.on_dispatch()
        return result.model_dump(mode="json")


def _assert_canonical_quote(
    client: GatewayTestClient,
    agent: int,
    body: dict[str, object],
    quote: dict[str, object],
    identity: str | None,
) -> dict[str, object]:
    assert identity
    canonical_quote = {
        **quote,
        "source_item_id": "a-different-renderer-cursor",
        "source_message_id": identity,
    }
    canonical_body = {**body, "quote": canonical_quote}
    canonical = client.post(f"/api/agents/{agent}/messages", json=canonical_body)
    assert canonical.status_code == 201, canonical.text
    forged = {
        **canonical_quote,
        "source_message_id": identity[:-1] + ("1" if identity[-1] == "0" else "0"),
    }
    rejected = client.post(f"/api/agents/{agent}/messages", json={**body, "quote": forged})
    assert rejected.status_code == 422, rejected.text
    return canonical_body


@pytest.mark.parametrize("source_kind", ["agent_chat", "agent_code", "code_output"])
def test_quote_http_reads_the_actual_complete_record_row(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    db_url: str,
    tmp_path: Path,
    source_kind: str,
) -> None:
    agent = _codex_agent(db_conn)
    session = "0190a000-0000-78ee-84ce-aefbf0c501d6"
    home = tmp_path / "home"
    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            harness="codex",
            session_id=session,
            cwd=str(tmp_path),
            model="m",
            created_at="2026-11-12T00:00:00Z",
            updated_at="2026-11-12T00:00:00Z",
            generation=1,
        )
    )
    fixture = (
        Path(__file__).parents[3]
        / "base/lm/harness/codex/transcript/tests/fixtures/rollout/session.jsonl"
    )
    record = tmp_path / "codex/sessions/2026/11/13" / f"rollout-2026-11-13T03-45-19-{session}.jsonl"
    record.parent.mkdir(parents=True)
    raw = fixture.read_bytes()
    _ = record.write_bytes(raw)
    pool: ConnectionPool = ConnectionPool(db_url, min_size=1, max_size=1)
    with pool:
        client.app.state.rpc = RecordOperationRunner(
            home,
            {"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "codex")},
            pool,
            expected_timeout_s=READ_TIMEOUT_S,
        )
        response = client.get(f"/api/agents/{agent}/timeline")
        assert response.status_code == 200, response.text
        head = TimelineResponse.model_validate_json(response.text)
        target = next(item for item in head.items if item.kind == source_kind)
        assert not target.activity_pending
        offset = int(target.item_id.split(".")[0][1:])
        assert raw.rfind(b"\n", 0, offset) + 1 == offset
        assert raw.find(b"\n", offset) + 1 > offset + 1
        quote: dict[str, object] = {
            "source_agent_id": agent,
            "source_item_id": target.item_id,
            "author": "Agent",
            "text": str(target.payload).strip()[:80],
        }
        body: dict[str, object] = {"content": "Explain this", "source": "user", "quote": quote}
        accepted = client.post(f"/api/agents/{agent}/messages", json=body)
        assert accepted.status_code == 201, accepted.text
        canonical_body = _assert_canonical_quote(
            client, agent, body, quote, target.source_message_id
        )
        quote["source_item_id"] = f"h{offset + 1}.0"
        rejected = client.post(f"/api/agents/{agent}/messages", json=body)
        assert rejected.status_code == 422, rejected.text
        quote["source_item_id"] = target.item_id
        FileSessionRegistry(harness_sessions_dir(home=home)).save(
            SessionRecord(
                agent_id=agent,
                harness="codex",
                session_id="replacement-session",
                cwd=str(tmp_path),
                model="m",
                created_at="2026-11-12T00:00:00Z",
                updated_at="2026-11-12T00:01:00Z",
                generation=2,
            )
        )
        assert record.exists()
        replaced = client.post(f"/api/agents/{agent}/messages", json=body)
        assert replaced.status_code == 422, replaced.text
        replaced = client.post(f"/api/agents/{agent}/messages", json=canonical_body)
        assert replaced.status_code == 422, replaced.text
    row = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert row is not None and row[0] == 2


@pytest.mark.parametrize(
    "answer",
    [
        ClusterOpFailed({"error": "quote_identity: Extra inputs are not permitted"}),
        ClusterOpUnreachable("runner unreachable"),
        {"items": [], "has_more": False, "size": 0},
    ],
)
def test_record_quote_with_a_runner_that_cannot_confirm_identity(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    answer: Exception | dict[str, object],
) -> None:
    agent = _codex_agent(db_conn)
    runner = ScriptedRunner(answer, expected_timeout_s=READ_TIMEOUT_S)
    client.app.state.rpc = runner
    quote: dict[str, object] = {
        "source_agent_id": agent,
        "source_item_id": "h413.0",
        "source_message_id": f"record:v1:413:current-session:{'a' * 64}",
        "author": "Agent",
        "text": "source",
    }
    body = {"content": "Explain", "source": "user", "quote": quote}
    unavailable = client.post(f"/api/agents/{agent}/messages", json=body)
    assert unavailable.status_code == 503, unavailable.text
    [(_, _, payload)] = runner.calls
    assert payload.get("quote_identity") == quote["source_message_id"]
    assert "anchor_item_id" not in payload

    legacy_answer: dict[str, object] = {
        "items": [TimelineItem(item_id="h413.0", kind="agent_chat", payload="source").model_dump()],
        "has_more": False,
        "size": 9800,
        "anchor_applied": True,
        "anchor_item_id": "h413.0",
    }
    runner.answer = legacy_answer
    del quote["source_message_id"]
    legacy = client.post(f"/api/agents/{agent}/messages", json=body)
    assert legacy.status_code == 201, legacy.text
    assert "quote_identity" not in runner.calls[-1][2]


@pytest.mark.parametrize(
    "initial, final",
    [
        ("idling", "idling"),
        ("terminated", "terminated"),
        ("running", "running"),
        ("idling", "running"),
        ("running", "idling"),
    ],
)
@pytest.mark.parametrize(
    "record_kind, partial",
    [("claude_code", p) for p in ["none", "line", "text", "next_line"]]
    + [("codex", "next_line"), ("codex_zstd", "next_line")],
)
def test_quote_record_activity_parity(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    db_url: str,
    tmp_path: Path,
    initial: str,
    final: str,
    partial: str,
    record_kind: str,
) -> None:
    harness = "codex" if record_kind.startswith("codex") else "claude_code"
    agent = _codex_agent(db_conn)
    db_conn.execute("UPDATE agents_meta SET harness=%s WHERE id=%s", (harness, agent))
    db_conn.commit()
    session = "parity-session"
    home = tmp_path / "home"
    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            harness=harness,
            session_id=session,
            cwd=str(tmp_path),
            model="m",
            created_at="2026-11-18T00:00:00Z",
            updated_at="2026-11-18T00:00:00Z",
            generation=1,
        )
    )
    _write_parity_record(tmp_path, harness, session, partial, record_kind)

    def status(value: str) -> None:
        db_conn.execute("UPDATE agents_meta SET status=%s WHERE id=%s", (value, agent))
        db_conn.commit()

    status(final)
    pool: ConnectionPool = ConnectionPool(db_url, min_size=1, max_size=1)
    with pool:
        runner = RecordOperationRunner(
            home,
            {"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "codex")},
            pool,
            expected_timeout_s=READ_TIMEOUT_S,
        )
        client.app.state.rpc = runner
        timeline = client.get(f"/api/agents/{agent}/timeline")
        assert timeline.status_code == 200, timeline.text
        if partial in {"none", "next_line"}:
            assert runner.raw_pending
            assert timeline.json()["items"][0]["activity_pending"] is (
                True if final == "running" else None
            )
        status(initial)
        runner.on_dispatch = lambda: status(final)
        response = client.post(
            f"/api/agents/{agent}/messages",
            json={
                "content": "Explain",
                "source": "user",
                "quote": {
                    "source_agent_id": agent,
                    "source_item_id": "h0.0",
                    "author": "Agent",
                    "text": "echo complete",
                },
            },
        )
        accepted = partial in {"none", "next_line"} and final != "running"
        assert response.status_code == (201 if accepted else 422), response.text
    row = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert row is not None and row[0] == int(accepted)


def _antigravity_record(tmp_path: Path, agent: int, session: str) -> tuple[Path, Path]:
    home = tmp_path / "home"
    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            harness="antigravity",
            session_id=session,
            cwd=str(tmp_path),
            model="m",
            created_at="2026-11-18T00:00:00Z",
            updated_at="2026-11-18T00:00:00Z",
            generation=1,
        )
    )
    record = (
        tmp_path
        / f".gemini/antigravity-cli/brain/{session}/.system_generated/logs/transcript_full.jsonl"
    )
    record.parent.mkdir(parents=True)
    return home, record


def test_antigravity_quote_reports_a_clipped_reconciliation_as_unavailable(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    db_url: str,
    tmp_path: Path,
) -> None:
    agent = _codex_agent(db_conn)
    _ = db_conn.execute("UPDATE agents_meta SET harness='antigravity' WHERE id=%s", (agent,))
    saved = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status, created_at, claimed_at, payload) "
        "VALUES (%s, 'selected', 'chat', 'user', 'done', %s, %s, %s::jsonb) RETURNING id",
        (
            agent,
            "2026-11-17T23:59:49Z",
            "2026-11-17T23:59:59Z",
            json.dumps({"harness_input_key": "selected-key"}),
        ),
    ).fetchone()
    db_conn.commit()
    assert saved is not None
    inbound_id = int(saved[0])
    home, record = _antigravity_record(tmp_path, agent, "quote-budget")
    row: dict[str, object] = {
        "status": "DONE",
        "created_at": "2026-11-18T00:00:00Z",
        "tool_calls": [],
    }
    _ = record.write_text(
        json.dumps(
            {**row, "type": "USER_INPUT", "content": "<USER_REQUEST>selected</USER_REQUEST>"}
        )
        + "\n"
    )
    ledger = inputs_path(record)
    record_sent_input(
        ledger, key="selected-key", min_offset=0, text_sha256=text_sha256("selected"), image_count=0
    )
    pool: ConnectionPool = ConnectionPool(db_url, min_size=1, max_size=1)
    with pool:
        client.app.state.rpc = RecordOperationRunner(
            home, {"HOME": str(tmp_path)}, pool, expected_timeout_s=READ_TIMEOUT_S
        )
        response = client.get(f"/api/agents/{agent}/timeline")
        assert response.status_code == 200, response.text
        [item] = [
            item
            for item in TimelineResponse.model_validate_json(response.text).items
            if item.inbound_id == inbound_id
        ]
        assert item.source_message_id is not None
        body = {
            "content": "Explain",
            "source": "user",
            "quote": {
                "source_agent_id": agent,
                "source_item_id": item.item_id,
                "source_message_id": item.source_message_id,
                "source_inbound_id": inbound_id,
                "author": "User",
                "text": "selected",
            },
        }
        url = f"/api/agents/{agent}/messages"
        accepted = client.post(url, json=body)
        assert accepted.status_code == 201, accepted.text

        with record.open("a") as handle:
            line = json.dumps({**row, "type": "PLANNER_RESPONSE", "content": "x" * 1024}) + "\n"
            _ = handle.write(line * (MAX_SCAN_BYTES // len(line) + 1))
        assert record.stat().st_size > MAX_SCAN_BYTES
        clipped = client.post(url, json=body)
        assert clipped.status_code == 503, clipped.text

        record_bound_inputs(ledger, {0: "selected-key"})
        proven = client.post(url, json=body)
        assert proven.status_code == 201, proven.text


@pytest.mark.parametrize("agent_status", ["idling", "terminated"])
@pytest.mark.parametrize("step_status", ["GENERATING", "RUNNING", "DONE"])
def test_quote_rejects_incomplete_antigravity_planner_text(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    db_url: str,
    tmp_path: Path,
    agent_status: str,
    step_status: str,
) -> None:
    agent = _codex_agent(db_conn)
    _ = db_conn.execute(
        "UPDATE agents_meta SET harness='antigravity', status=%s WHERE id=%s", (agent_status, agent)
    )
    db_conn.commit()
    home, record = _antigravity_record(tmp_path, agent, "planner")
    _ = record.write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "status": step_status,
                "created_at": "2026-11-18T00:00:00Z",
                "content": "planner text",
                "tool_calls": [],
            }
        )
        + "\n"
    )
    pool: ConnectionPool = ConnectionPool(db_url, min_size=1, max_size=1)
    with pool:
        client.app.state.rpc = RecordOperationRunner(
            home, {"HOME": str(tmp_path)}, pool, expected_timeout_s=READ_TIMEOUT_S
        )
        for source in [
            {"source_item_id": "h0.0"},
            {
                "source_item_id": "layout-independent",
                "source_message_id": record_identity(agent, "antigravity", "planner", 0, "agy:0"),
            },
        ]:
            response = client.post(
                f"/api/agents/{agent}/messages",
                json={
                    "content": "Explain",
                    "source": "user",
                    "quote": {
                        "source_agent_id": agent,
                        "author": "Agent",
                        "text": "planner text",
                        **source,
                    },
                },
            )
            assert response.status_code == (201 if step_status == "DONE" else 422), response.text
    row = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert row is not None and row[0] == 2 * int(step_status == "DONE")


def _write_parity_record(
    tmp_path: Path, harness: str, session: str, partial: str, record_kind: str
) -> None:
    record = tmp_path / ".claude/projects/test" / f"{session}.jsonl"
    if harness == "codex":
        record = tmp_path / "codex/sessions/2026/11/18" / f"rollout-test-{session}.jsonl"
        if record_kind == "codex_zstd":
            record = record.with_suffix(".jsonl.zst")
    record.parent.mkdir(parents=True)
    raw = json.dumps(
        {
            "timestamp": "2026-11-18T00:00:00Z",
            "type": "assistant",
            "uuid": "parity-message",
            "isAbortedMidStream": partial == "text",
            "message": {
                "id": "parity-message",
                "content": [
                    {
                        "type": "text" if partial == "text" else "tool_use",
                        "text": "unfinished text",
                        "id": "call-parity",
                        "name": "Bash",
                        "input": {"command": "echo complete"},
                    }
                ],
            },
        }
    ).encode()
    if harness == "codex":
        fixture = (
            Path(__file__).parents[3]
            / "base/lm/harness/codex/transcript/tests/fixtures/rollout/session.jsonl"
        )
        row = next(
            json.loads(line)
            for line in fixture.read_text().splitlines()
            if '"CommandExecution"' in line
        )
        row["payload"]["item"]["status"] = "inProgress"
        raw = json.dumps(row).encode()
    content = (
        raw
        + (b"" if partial == "line" else b"\n")
        + (b'{"type":"assistant"' if partial == "next_line" else b"")
    )

    _ = record.write_bytes(
        zstandard.ZstdCompressor().compress(content) if record_kind == "codex_zstd" else content
    )
