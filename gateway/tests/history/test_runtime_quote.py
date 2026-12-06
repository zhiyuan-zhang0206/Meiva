import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi import HTTPException, Request
from psycopg_pool import ConnectionPool
from starlette.applications import Starlette

from base.agents.history.runtime_locators import source_key
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PICKUP
from base.agents.messages.quote import Quote, QuoteV2, RuntimeQuoteEvidence
from base.agents.runtime_events import reader
from base.agents.runtime_events.model import key_bytes
from base.api_contracts.runtime_event import RuntimeBodyState
from base.api_contracts.user_delivery import UserDeliveryMode
from base.config import settings
from gateway.agents.history.runtime_timeline import resolve_quote_body
from gateway.message_admission.quote_source import (
    ResolveRuntimeQuote,
    RuntimeQuoteAppState,
    resolve_runtime_quote,
)
from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.events.test_questions_endpoint import seed_agent

pytestmark = pytest.mark.usefixtures("gateway_data_plane")


def _seed_quote_event(db_conn: psycopg.Connection, *, seq: int = 42) -> tuple[int, str]:
    agent = seed_agent(db_conn)
    context = uuid4()
    key = source_key(agent, "reply", f"item-{seq}", "reply")
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,'meiva','birth') ON CONFLICT DO NOTHING",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq,retention_floor) "
            "VALUES (%s,0,%s,true,%s,0)",
            (agent, context, seq),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
            "semantic_digest,provenance,visible,quote_eligible,started_at,ended_at,"
            "checkpoint_id,start_pos,end_pos,block_pos,anchor_digest) "
            "VALUES (%s,%s,0,%s,'reply',%s,%s,'native',true,true,"
            "'2026-12-04T05:00:00.000Z','2026-12-04T05:00:00.000Z','chk-1',0,1,0,%s)",
            (agent, seq, context, key_bytes(key), bytes(32), bytes(32)),
        )
    return agent, key


def _make_request(pool: object, resolver: ResolveRuntimeQuote) -> Request:
    app = Starlette()
    state = RuntimeQuoteAppState(
        {
            "db_pool": pool,
            "gateway_config": SimpleNamespace(
                user_delivery_mode=UserDeliveryMode.PREFIX, timeline_read_timeout_seconds=3.0
            ),
            "resolve_runtime_quote_body": resolver,
        }
    )
    app.state = state
    return Request({"type": "http", "app": app, "headers": []})


def test_resolve_runtime_quote_accepts_rendered_markdown_selection(
    db_conn: psycopg.Connection,
) -> None:
    agent, key = _seed_quote_event(db_conn, seq=42)
    selection = "`clipboard_read` returns a **JSON envelope**\n\n```json\n{}\n```"

    async def resolver(
        _req: Request,
        _row: reader.EventRow,
        _bindings: dict[UUID, reader.RecordBinding],
        _mode: UserDeliveryMode,
    ) -> RuntimeQuoteEvidence:
        return RuntimeQuoteEvidence(
            state=RuntimeBodyState.AVAILABLE,
            text=(
                "1. **`clipboard_read` returns a JSON envelope**\n\n"
                "- See [docs](https://example.com)"
            ),
            author="Agent",
            created_at="2026-12-03T07:00:00Z",
            running=False,
        )

    quote_v2 = QuoteV2(source_key=key, seq="42", selection=selection)
    with ConnectionPool(settings.data_plane.db_url, min_size=1, max_size=2) as pool:
        resolved = asyncio.run(
            resolve_runtime_quote(_make_request(pool, resolver), agent, quote_v2)
        )

    assert resolved == Quote(
        source_agent_id=agent,
        source_item_id=key,
        source_seq="42",
        author="Agent",
        created_at="2026-12-03T07:00:00Z",
        text=selection,
    )


def test_resolve_runtime_quote_rejects_running_source(db_conn: psycopg.Connection) -> None:
    agent, key = _seed_quote_event(db_conn, seq=43)

    async def resolver(
        _req: Request,
        _row: reader.EventRow,
        _bindings: dict[UUID, reader.RecordBinding],
        _mode: UserDeliveryMode,
    ) -> RuntimeQuoteEvidence:
        return RuntimeQuoteEvidence(
            state=RuntimeBodyState.AVAILABLE,
            text="Streaming partial reply",
            author="Agent",
            created_at="2026-12-03T07:00:00Z",
            running=True,
        )

    quote_v2 = QuoteV2(source_key=key, seq="43", selection="Streaming")
    with (
        ConnectionPool(settings.data_plane.db_url, min_size=1, max_size=2) as pool,
        pytest.raises(HTTPException) as exc_info,
    ):
        _ = asyncio.run(resolve_runtime_quote(_make_request(pool, resolver), agent, quote_v2))

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "Quote source is still running"


@pytest.mark.parametrize("state", [RuntimeBodyState.EXPIRED, RuntimeBodyState.WITHDRAWN])
def test_resolve_runtime_quote_returns_410_when_withdrawn_or_expired(
    db_conn: psycopg.Connection,
    state: RuntimeBodyState,
) -> None:
    agent, key = _seed_quote_event(db_conn, seq=44)

    async def resolver(
        _req: Request,
        _row: reader.EventRow,
        _bindings: dict[UUID, reader.RecordBinding],
        _mode: UserDeliveryMode,
    ) -> RuntimeQuoteEvidence:
        return RuntimeQuoteEvidence(state=state, text=None)

    quote_v2 = QuoteV2(source_key=key, seq="44", selection="some selection")
    with (
        ConnectionPool(settings.data_plane.db_url, min_size=1, max_size=2) as pool,
        pytest.raises(HTTPException) as exc_info,
    ):
        _ = asyncio.run(resolve_runtime_quote(_make_request(pool, resolver), agent, quote_v2))

    assert exc_info.value.status_code == 410


def test_resolve_runtime_quote_returns_503_when_body_unavailable(
    db_conn: psycopg.Connection,
) -> None:
    agent, key = _seed_quote_event(db_conn, seq=45)

    async def resolver(
        _req: Request,
        _row: reader.EventRow,
        _bindings: dict[UUID, reader.RecordBinding],
        _mode: UserDeliveryMode,
    ) -> RuntimeQuoteEvidence:
        return RuntimeQuoteEvidence(state=RuntimeBodyState.OFFLINE, text=None)

    quote_v2 = QuoteV2(source_key=key, seq="45", selection="some selection")
    with (
        ConnectionPool(settings.data_plane.db_url, min_size=1, max_size=2) as pool,
        pytest.raises(HTTPException) as exc_info,
    ):
        _ = asyncio.run(resolve_runtime_quote(_make_request(pool, resolver), agent, quote_v2))

    assert exc_info.value.status_code == 503


def test_resolve_runtime_quote_returns_422_when_row_missing_or_out_of_scope(
    db_conn: psycopg.Connection,
) -> None:
    agent, _key = _seed_quote_event(db_conn, seq=46)
    missing_key = source_key(agent, "reply", "missing-item", "reply")

    async def resolver(
        _req: Request,
        _row: reader.EventRow,
        _bindings: dict[UUID, reader.RecordBinding],
        _mode: UserDeliveryMode,
    ) -> RuntimeQuoteEvidence:
        raise AssertionError("resolver should not be called when quote_event returns None")

    quote_v2 = QuoteV2(source_key=missing_key, seq="46", selection="some selection")
    with (
        ConnectionPool(settings.data_plane.db_url, min_size=1, max_size=2) as pool,
        pytest.raises(HTTPException) as exc_info,
    ):
        _ = asyncio.run(resolve_runtime_quote(_make_request(pool, resolver), agent, quote_v2))

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "Quote source is outside the current conversation scope"


def _assert_pending_handoff(agent: int, inbound_id: int) -> None:
    path = f"/api/agents/{agent}"
    headers = {"X-Meiva-Pending-Bridge": str(inbound_id)}
    with gateway_test_client() as client:
        pending = client.get(f"{path}/pending").json()
        web_response = client.get(f"{path}/pending", headers=headers)
        web_pending = web_response.json()
        snapshot = client.get(f"{path}/conversation-snapshot", headers=headers).json()
    assert web_response.headers["cache-control"] == "no-store"
    assert "x-meiva-pending-bridge" in web_response.headers["vary"].lower()
    assert pending == []
    assert [row["id"] for row in web_pending] == [inbound_id]
    assert snapshot["pending"] == web_pending


@pytest.mark.parametrize("status", ["claimed", "pending", "done"])
def test_quote_and_reload_a_picked_up_inbox_input_without_record_coordinates(
    db_conn: psycopg.Connection,
    status: str,
) -> None:
    agent = seed_agent(db_conn)
    other_agent = seed_agent(db_conn)
    context, block = uuid4(), uuid4()
    key = source_key(agent, "input", str(block), "input_ack")
    bare_key = source_key(agent, "input", "legacy", "input_ack")
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,'antigravity','birth') "
            "ON CONFLICT (agent_id,seq) DO UPDATE SET harness='antigravity'",
            (agent,),
        )
        row = db_conn.execute(
            "INSERT INTO inbound_messages(agent_id,kind,source,content,status,payload) "
            "VALUES (%s,'chat','user','Browser message',%s,jsonb_build_object(%s::text,true)) RETURNING id",
            (agent, status, EXTERNAL_TIMELINE_PICKUP),
        ).fetchone()
        assert row is not None
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq,retention_floor) "
            "VALUES (%s,0,%s,true,2,0)",
            (agent, context),
        )
        for seq, event_key, event_block in ((1, key, block), (2, bare_key, None)):
            _ = db_conn.execute(
                "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
                "semantic_digest,provenance,visible,quote_eligible,block_id,fact_ref) "
                "VALUES (%s,%s,0,%s,'input_ack',%s,%s,'inbound',true,false,%s,%s)",
                (agent, seq, context, key_bytes(event_key), bytes(32), event_block, row[0]),
            )
    with gateway_test_client() as client:
        page = client.get(f"/api/agents/{agent}/timeline/v2").json()
    assert page["quote_eligible"] == ["1"]
    assert page["items"][0]["kind"] == "input"
    assert page["items"][0]["body"]["text"] == "Browser message"
    assert page["items"][0]["body"]["inbound_id"] == row[0]
    assert page["items"][1]["body"] == {"type": "input_ack", "inbound_id": row[0]}
    _assert_pending_handoff(agent, row[0])

    query = QuoteV2(source_key=key, seq="1", selection="Browser message")
    with ConnectionPool(settings.data_plane.db_url, min_size=1, max_size=2) as pool:
        req = _make_request(pool, resolve_quote_body)
        quote = asyncio.run(resolve_runtime_quote(req, agent, query))
        with pytest.raises(HTTPException, match="outside the current conversation scope"):
            _ = asyncio.run(resolve_runtime_quote(req, other_agent, query))
    assert quote.source_item_id == key
    assert quote.author == "user"
    assert quote.text == "Browser message"
    if status == "pending":
        with db_conn.transaction():
            _ = db_conn.execute(
                "UPDATE agent_runtime_streams SET last_seq=130 WHERE agent_id=%s", (agent,)
            )
        with gateway_test_client() as client:
            recent = client.get(
                f"/api/agents/{agent}/pending", headers={"X-Meiva-Pending-Bridge": str(row[0])}
            )
        assert recent.json() == []
