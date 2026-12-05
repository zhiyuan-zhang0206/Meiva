from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import ConnectionPool
from starlette.requests import Request

from base.agents.history.runtime_locators import (
    MAX_BODY_BATCH,
    RECORD_BODY_CAPABILITY,
    NativeBodyBatch,
    RecordBodyBatch,
    anchor_digest,
    source_key,
)
from base.agents.history.timeline_item import ResolvedTimelineBody, TimelineItem
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.read import read_sealed_record_bodies
from base.agents.runtime_events import reader
from base.agents.runtime_events.model import key_bytes
from base.agents.to_user.delivery.reference import record_reference
from base.agents.to_user.delivery.store import publish
from base.api_contracts.runtime_event import RuntimeBodyState
from base.api_contracts.user_delivery import PublishMessage, UserDeliveryMode
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, RecordFile, UnreadRows
from gateway.agents.history.runtime_timeline import resolve_rows
from gateway.agents.to_user.publication_body import latest_publications
from gateway.agents.to_user.publications import UserMessageFeed
from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.events.test_questions_endpoint import seed_agent
from ops.rpc_schemas import RecordBodyBatchResult

pytestmark = pytest.mark.usefixtures("gateway_data_plane")

DIGEST = "0" * 64
DIGEST_BYTES = bytes(32)


class CountingPool:
    def __init__(self, inner: ConnectionPool) -> None:
        self._inner = inner
        self.checkouts = 0

    @contextmanager
    def connection(self, timeout: float | None = None) -> Generator[psycopg.Connection]:
        self.checkouts += 1
        with self._inner.connection(timeout=timeout) as conn:
            yield conn

    def close(self, timeout: float = 5.0) -> None:
        self._inner.close(timeout=timeout)


class FakeBatchRunner:
    def __init__(
        self,
        resolver: Callable[[int, str], ResolvedTimelineBody],
    ) -> None:
        self._resolver = resolver
        self.batch_reader: Callable[[RecordBodyBatch], RecordBodyBatchResult] | None = None
        self.batch_sizes: list[int] = []
        self.status_probes = 0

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
        assert target_machine == "main-mini"
        if kind == "status_probe":
            self.status_probes += 1
            return {RECORD_BODY_CAPABILITY: [1]}
        assert kind == "harness_timeline_read"
        batch = RecordBodyBatch.model_validate(payload["body_batch"])
        assert 1 <= len(batch.locators) <= MAX_BODY_BATCH
        self.batch_sizes.append(len(batch.locators))
        return self.resolve_batch(batch).model_dump(mode="json")

    def resolve_batch(self, batch: RecordBodyBatch) -> RecordBodyBatchResult:
        if self.batch_reader is not None:
            return self.batch_reader(batch)
        return RecordBodyBatchResult(
            wire_version=1,
            bodies=tuple(self._resolver(int(loc.seq), loc.source_key) for loc in batch.locators),
        )


def _seed_external_stream(
    conn: psycopg.Connection,
    agent_id: int,
    *,
    last_seq: int,
    machine: str = "main-mini",
    harness: str = "codex",
) -> tuple[UUID, UUID]:
    context_id = uuid4()
    binding_id = uuid4()
    seal_id = uuid4()
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,%s,'birth') ON CONFLICT DO NOTHING",
        (agent_id, harness),
    )
    _ = conn.execute(
        "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq) "
        "VALUES (%s,0,%s,true,%s)",
        (agent_id, context_id, last_seq),
    )
    _ = conn.execute(
        """
        INSERT INTO runtime_record_bindings(
            binding_id,agent_id,epoch,session_id,harness,machine,
            placement_revision,process_generation,state,revision
        )
        VALUES (%s,%s,0,'sess-1',%s,%s,1,1,'active',1)
        """,
        (binding_id, agent_id, harness, machine),
    )
    _ = conn.execute(
        """
        INSERT INTO runtime_source_watermarks(
            binding_id,source_kind,source_identity,locator,record_revision,
            epoch_start,legacy_settled_cut,handoff_end,
            start_anchor_digest,handoff_anchor_digest,
            complete_position,ordinal,anchor_digest,seal_id
        )
        VALUES (%s,'record','sess-1','/tmp/sess-1.jsonl','rev-1',0,0,0,%s,%s,%s,%s,%s,%s)
        """,
        (binding_id, DIGEST, DIGEST, max(last_seq * 10 + 10, 10), last_seq, DIGEST, seal_id),
    )
    return context_id, binding_id


def _insert_external_reply_event(
    conn: psycopg.Connection,
    agent_id: int,
    *,
    seq: int,
    context_id: UUID,
    binding_id: UUID,
    visible: bool = True,
    kind: str = "reply",
    provenance: str = "provider",
) -> bytes:
    key = key_bytes(source_key(agent_id, "codex", f"reply-{seq}", "0"))
    start_pos = (seq - 1) * 10
    end_pos = start_pos + 5
    _ = conn.execute(
        """
        INSERT INTO agent_runtime_events(
            agent_id,seq,epoch,context_id,kind,source_key,semantic_digest,
            provenance,visible,quote_eligible,started_at,ended_at,binding_id,
            start_pos,end_pos,block_pos,anchor_digest
        )
        VALUES (%s,%s,0,%s,%s,%s,%s,%s,%s,%s,
                '2026-12-04T05:00:00.000Z','2026-12-04T05:00:00.000Z',
                %s,%s,%s,0,%s)
        """,
        (
            agent_id,
            seq,
            context_id,
            kind,
            key,
            DIGEST_BYTES,
            provenance,
            visible,
            visible,
            binding_id,
            start_pos,
            end_pos,
            DIGEST_BYTES,
        ),
    )
    return key


def _resolved_chat(
    seq: int,
    source_key_wire: str,
    text: str,
    *,
    user_facing: bool = True,
    kind: Literal["agent_chat", "agent_reasoning"] = "agent_chat",
) -> ResolvedTimelineBody:
    return ResolvedTimelineBody(
        seq=str(seq),
        source_key=source_key_wire,
        body_state=RuntimeBodyState.AVAILABLE,
        item=TimelineItem(item_id=f"item-{seq}", kind=kind, payload=text, user_facing=user_facing),
    )


def test_publication_events_batches_and_filters_matching_replies(
    db_conn: psycopg.Connection,
) -> None:
    aid = seed_agent(db_conn)
    with db_conn.transaction():
        context_id, binding_id = _seed_external_stream(db_conn, aid, last_seq=5)
        k1 = _insert_external_reply_event(
            db_conn, aid, seq=1, context_id=context_id, binding_id=binding_id
        )
        k2 = _insert_external_reply_event(
            db_conn, aid, seq=2, context_id=context_id, binding_id=binding_id, visible=False
        )
        k3 = _insert_external_reply_event(
            db_conn, aid, seq=3, context_id=context_id, binding_id=binding_id, kind="reasoning"
        )
        k4 = _insert_external_reply_event(
            db_conn, aid, seq=4, context_id=context_id, binding_id=binding_id, provenance="inbound"
        )
        k5 = _insert_external_reply_event(
            db_conn, aid, seq=5, context_id=context_id, binding_id=binding_id
        )

    assert reader.publication_events(db_conn, aid, []) == {}
    found = reader.publication_events(db_conn, aid, [k5, k1, k2, k3, k4, k1])
    assert set(found) == {k1, k5}
    assert found[k1].seq == 1
    assert found[k5].seq == 5
    assert reader.publication_event(db_conn, aid, k1) == found[k1]
    assert reader.publication_event(db_conn, aid, k2) is None


def test_get_user_messages_batches_db_and_rpc_for_mixed_publications(
    db_conn: psycopg.Connection,
) -> None:
    aid = seed_agent(db_conn)
    now = datetime.now(UTC)
    with db_conn.transaction():
        context_id, binding_id = _seed_external_stream(db_conn, aid, last_seq=6)
        _ = publish(
            db_conn,
            aid,
            "inline:0",
            PublishMessage(content="inline-before", suggestions=[]),
            mode=UserDeliveryMode.NAIVE,
            created_at=now,
        )
        for seq in range(1, 7):
            key = _insert_external_reply_event(
                db_conn, aid, seq=seq, context_id=context_id, binding_id=binding_id
            )
            _ = record_reference(
                db_conn, aid, f"ref:{seq}", key, mode=UserDeliveryMode.NAIVE, created_at=now
            )
            if seq == 3:
                _ = publish(
                    db_conn,
                    aid,
                    "inline:mid",
                    PublishMessage(content="inline-middle", suggestions=[]),
                    mode=UserDeliveryMode.NAIVE,
                    created_at=now,
                )
        _ = publish(
            db_conn,
            aid,
            "inline:end",
            PublishMessage(content="inline-after", suggestions=[]),
            mode=UserDeliveryMode.NAIVE,
            created_at=now,
        )

    runner = FakeBatchRunner(lambda seq, key: _resolved_chat(seq, key, f"hydrated-{seq}"))
    with gateway_test_client() as client:
        pool = CountingPool(client.app.state.db_pool)
        client.app.state.db_pool = pool
        client.app.state.rpc = runner
        response = client.get(f"/api/agents/{aid}/user-messages")
    assert response.status_code == 200, response.text
    feed = UserMessageFeed.model_validate(response.json())
    assert [item.content for item in feed.items] == [
        "inline-before",
        "hydrated-1",
        "hydrated-2",
        "hydrated-3",
        "inline-middle",
        "hydrated-4",
        "hydrated-5",
        "hydrated-6",
        "inline-after",
    ]
    assert pool.checkouts == 2
    assert runner.batch_sizes == [6]


def test_get_user_messages_preserves_other_rows_when_event_or_body_unavailable(
    db_conn: psycopg.Connection,
) -> None:
    aid = seed_agent(db_conn)
    now = datetime.now(UTC)
    with db_conn.transaction():
        context_id, binding_id = _seed_external_stream(db_conn, aid, last_seq=2)
        k1 = _insert_external_reply_event(
            db_conn, aid, seq=1, context_id=context_id, binding_id=binding_id
        )
        k2 = _insert_external_reply_event(
            db_conn, aid, seq=2, context_id=context_id, binding_id=binding_id
        )
        _ = record_reference(db_conn, aid, "ref:1", k1, mode=UserDeliveryMode.NAIVE, created_at=now)
        _ = record_reference(db_conn, aid, "ref:2", k2, mode=UserDeliveryMode.NAIVE, created_at=now)

    runner = FakeBatchRunner(
        lambda seq, key: _resolved_chat(seq, key, f"body-{seq}", user_facing=(seq == 1))
    )
    with gateway_test_client() as client:
        client.app.state.rpc = runner
        res = client.get(f"/api/agents/{aid}/user-messages")
    assert res.status_code == 200
    messages = UserMessageFeed.model_validate(res.json()).items
    assert [(m.source_key, m.content, m.body_state) for m in messages] == [
        ("ref:1", "body-1", None),
        ("ref:2", None, "temporarily_unavailable"),
    ]
    assert runner.batch_sizes == [2]

    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_runtime_events SET visible=false, quote_eligible=false "
            "WHERE agent_id=%s AND seq=2",
            (aid,),
        )

    unused_runner = FakeBatchRunner(lambda seq, key: _resolved_chat(seq, key, f"body-{seq}"))
    with gateway_test_client() as client:
        client.app.state.rpc = unused_runner
        res = client.get(f"/api/agents/{aid}/user-messages")
    assert res.status_code == 200
    messages = UserMessageFeed.model_validate(res.json()).items
    assert [(m.source_key, m.content, m.body_state) for m in messages] == [
        ("ref:1", "body-1", None),
        ("ref:2", None, "temporarily_unavailable"),
    ]
    assert unused_runner.batch_sizes == [1]


def test_latest_publications_batches_and_returns_none_for_unavailable_rows(
    db_conn: psycopg.Connection,
) -> None:
    aid = seed_agent(db_conn)
    now = datetime.now(UTC)
    with db_conn.transaction():
        context_id, binding_id = _seed_external_stream(db_conn, aid, last_seq=5)
        for seq in range(1, 6):
            key = _insert_external_reply_event(
                db_conn, aid, seq=seq, context_id=context_id, binding_id=binding_id
            )
            _ = record_reference(
                db_conn, aid, f"ref:{seq}", key, mode=UserDeliveryMode.NAIVE, created_at=now
            )

    def resolve_partial(seq: int, key: str) -> ResolvedTimelineBody:
        if seq == 4:
            return ResolvedTimelineBody(
                seq=str(seq),
                source_key=key,
                body_state=RuntimeBodyState.OFFLINE,
            )
        if seq == 2:
            return _resolved_chat(seq, key, "hidden", user_facing=False)
        return _resolved_chat(seq, key, f"msg-{seq}")

    runner = FakeBatchRunner(resolve_partial)
    with gateway_test_client() as client:
        pool = CountingPool(client.app.state.db_pool)
        client.app.state.db_pool = pool
        client.app.state.rpc = runner
        fake_request = cast(Request, SimpleNamespace(scope={"app": client.app}))
        latest = asyncio.run(latest_publications(fake_request, aid))

    assert pool.checkouts == 2
    assert runner.batch_sizes == [5]
    assert [content for _, content in latest] == ["msg-5", None, "msg-3", None, "msg-1"]


def test_get_user_messages_chunks_maximum_page_and_probes_runner_once(
    db_conn: psycopg.Connection,
) -> None:
    total = 200
    aid = seed_agent(db_conn)
    now = datetime.now(UTC)
    with db_conn.transaction():
        context_id, binding_id = _seed_external_stream(db_conn, aid, last_seq=total)
        for seq in range(1, total + 1):
            key = _insert_external_reply_event(
                db_conn, aid, seq=seq, context_id=context_id, binding_id=binding_id
            )
            _ = record_reference(
                db_conn, aid, f"ref:{seq}", key, mode=UserDeliveryMode.NAIVE, created_at=now
            )

    runner = FakeBatchRunner(lambda seq, key: _resolved_chat(seq, key, f"bulk-{seq}"))
    with gateway_test_client() as client:
        pool = CountingPool(client.app.state.db_pool)
        client.app.state.db_pool = pool
        client.app.state.rpc = runner
        response = client.get(f"/api/agents/{aid}/user-messages?limit={total}")
    assert response.status_code == 200, response.text
    feed = UserMessageFeed.model_validate(response.json())
    assert len(feed.items) == total
    assert [item.content for item in feed.items] == [f"bulk-{seq}" for seq in range(1, total + 1)]
    assert pool.checkouts == 2
    assert sorted(runner.batch_sizes) == [72, 128]
    assert runner.status_probes == 1


def test_get_user_messages_defaults_to_bounded_tail_for_newest(
    db_conn: psycopg.Connection,
) -> None:
    total = 250
    limit = 100
    aid = seed_agent(db_conn)
    now = datetime.now(UTC)
    with db_conn.transaction():
        context_id, binding_id = _seed_external_stream(db_conn, aid, last_seq=total)
        for seq in range(1, total + 1):
            key = _insert_external_reply_event(
                db_conn, aid, seq=seq, context_id=context_id, binding_id=binding_id
            )
            _ = record_reference(
                db_conn, aid, f"ref:{seq}", key, mode=UserDeliveryMode.NAIVE, created_at=now
            )

    runner = FakeBatchRunner(lambda seq, key: _resolved_chat(seq, key, f"tail-{seq}"))
    with gateway_test_client() as client:
        pool = CountingPool(client.app.state.db_pool)
        client.app.state.db_pool = pool
        client.app.state.rpc = runner
        response = client.get(f"/api/agents/{aid}/user-messages?newest=true")
    assert response.status_code == 200, response.text
    feed = UserMessageFeed.model_validate(response.json())
    assert len(feed.items) == limit
    assert [item.content for item in feed.items] == [
        f"tail-{seq}" for seq in range(total - limit + 1, total + 1)
    ]
    assert [item.id for item in feed.items] == sorted(item.id for item in feed.items)
    assert pool.checkouts == 2
    assert runner.batch_sizes == [limit]


def test_sparse_publication_and_timeline_pages_read_recorded_claude_replies(
    db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    repo = Path(__file__).parents[3]
    first = (
        repo / "tests/fixtures/runtime_timeline/recorded/claude_code/record.jsonl"
    ).read_bytes()
    second = (
        repo / "base/lm/harness/claude/transcript/tests/fixtures/long_session/main.jsonl"
    ).read_bytes()
    path = tmp_path / "long-claude.jsonl"
    padding_row = second.splitlines(keepends=True)[0]
    padding = padding_row * (MAX_BLOCK_BYTES // len(padding_row) + 1)
    second_group = len(first) + len(second) + len(padding)
    _ = path.write_bytes(first + second + padding + first + second)
    recordings = (
        (0, first),
        (len(first), second),
        (second_group, first),
        (second_group + len(first), second),
    )

    aid = seed_agent(db_conn)
    expected: list[str] = []
    with db_conn.transaction():
        context, binding = _seed_external_stream(
            db_conn, aid, last_seq=len(recordings), harness="claude_code"
        )
        _ = db_conn.execute(
            "UPDATE runtime_source_watermarks SET complete_position=%s WHERE binding_id=%s",
            (path.stat().st_size, binding),
        )
        for seq, (base, recording) in enumerate(recordings, 1):
            start, line, text = _recorded_text_reply(recording)
            expected.append(text)
            key = _insert_external_reply_event(
                db_conn, aid, seq=seq, context_id=context, binding_id=binding
            )
            _ = db_conn.execute(
                "UPDATE agent_runtime_events SET start_pos=%s,end_pos=%s,anchor_digest=%s "
                "WHERE agent_id=%s AND seq=%s",
                (
                    base + start,
                    base + start + len(line),
                    bytes.fromhex(anchor_digest(json.loads(line))),
                    aid,
                    seq,
                ),
            )
            _ = record_reference(
                db_conn,
                aid,
                f"ref:{seq}",
                key,
                mode=UserDeliveryMode.NAIVE,
                created_at=datetime.now(UTC),
            )

    runner = FakeBatchRunner(lambda seq, key: _resolved_chat(seq, key, "fake"))
    runner.batch_reader = lambda batch: RecordBodyBatchResult.from_batch(
        batch,
        RuntimeBodyState.REVISION_PENDING,
        read_sealed_record_bodies(
            RecordFile(path),
            batch,
            start_anchor=DIGEST,
            policy=ReplyPolicy(False, "naive"),
            render_tool=format_tool_use,
            load_sent=lambda _until, _wanted: {},
            unread=UnreadRows(),
        ),
    )
    with gateway_test_client() as client:
        client.app.state.rpc = runner
        feed = client.get(f"/api/agents/{aid}/user-messages?newest=true&limit=4")
        page = client.get(f"/api/agents/{aid}/timeline/v2?after_seq=0&limit=4")
    assert feed.status_code == 200, feed.text
    assert [item.content for item in UserMessageFeed.model_validate(feed.json()).items] == expected
    assert page.status_code == 200, page.text
    items = page.json()["items"]
    assert [item["body_state"] for item in items] == ["available"] * len(expected)
    assert [item["body"]["text"] for item in items] == expected
    assert runner.batch_sizes == [2, 2, 2, 2]
    assert runner.status_probes == 2


def _recorded_text_reply(recording: bytes) -> tuple[int, bytes, str]:
    offset = 0
    for line in recording.splitlines(keepends=True):
        row = json.loads(line)
        if row.get("type") == "assistant":
            blocks = row.get("message", {}).get("content", [])
            if len(blocks) == 1 and blocks[0].get("type") == "text":
                return offset, line, str(blocks[0]["text"])
        offset += len(line)
    raise AssertionError("The recorded fixture must contain an assistant reply")


def test_resolve_rows_chunks_over_max_body_batch_for_native_events() -> None:
    total = 300
    context_id = uuid4()
    from datetime import UTC, datetime

    ts = datetime(2026, 12, 4, 5, 0, tzinfo=UTC)
    rows = [
        reader.EventRow(
            agent_id=42,
            seq=seq,
            epoch=0,
            context_id=context_id,
            kind="reply",
            source_key=key_bytes(source_key(42, "native", f"r-{seq}", "0")),
            turn_id=None,
            block_id=None,
            provenance="native",
            quote_eligible=True,
            started_at=ts,
            ended_at=ts,
            binding_id=None,
            checkpoint_id="cp-1",
            start_pos=seq - 1,
            end_pos=total + 10,
            block_pos=0,
            anchor_digest=DIGEST_BYTES,
            fact_ref=None,
            fact_code=None,
            related_key=None,
            member_from=None,
            member_to=None,
        )
        for seq in range(1, total + 1)
    ]
    rows_with_dup = [*rows, rows[0]]
    chunk_sizes: list[int] = []

    def fake_resolve_native(
        request: Request, batch: NativeBodyBatch
    ) -> tuple[ResolvedTimelineBody, ...]:
        assert 1 <= len(batch.locators) <= MAX_BODY_BATCH
        chunk_sizes.append(len(batch.locators))
        return tuple(
            _resolved_chat(int(loc.seq), loc.source_key, f"native-{loc.seq}")
            for loc in batch.locators
        )

    with gateway_test_client() as client:
        fake_request = cast(Request, SimpleNamespace(scope={"app": client.app}))
        resolved = asyncio.run(
            resolve_rows(
                fake_request,
                rows_with_dup,
                {},
                UserDeliveryMode.NAIVE,
                native_reader=fake_resolve_native,
            )
        )
    assert len(resolved) == total
    assert sorted(chunk_sizes) == [44, 128, 128]
    first_item = resolved[1].item
    last_item = resolved[total].item
    assert first_item is not None and first_item.payload == "native-1"
    assert last_item is not None and last_item.payload == f"native-{total}"
