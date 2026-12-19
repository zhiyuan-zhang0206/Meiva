from __future__ import annotations

import time
from pathlib import Path

from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.outbox import (
    OutboxEvent,
    append_sync_event,
    apply_peer_sync_batch,
    compact_outbox,
    mark_peer_unreachable,
    read_outbox_since,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.summaries import (
    AgentSummaryInput,
    read_cluster_agent_summaries,
    upsert_local_agent_summary,
)


def test_upsert_local_agent_summary_writes_the_outbox_event(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    with host_db_connection(host_db) as conn:
        seq = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(
                agent_id=101,
                agent_uuid="uuid-101",
                host="main-mini",
                name="Coordinator",
                status="running",
                model="claude-sonnet",
                harness="claude",
                last_message_preview="Working on Wave 6",
                last_activity_at="2026-12-15T01:10:00Z",
                unread_count=2,
                updated_at="2026-12-15T01:10:00Z",
            ),
        )
        events, head_seq = read_outbox_since(conn, since_seq=0)
        assert seq == 1
        assert head_seq == 1
        assert len(events) == 1
        assert events[0].kind == "agent_summary"
        assert events[0].entity_key == "101"
        assert events[0].payload()["name"] == "Coordinator"


def test_client_owned_summary_publishes_no_status(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    with host_db_connection(host_db) as conn:
        _ = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(
                agent_id=101,
                agent_uuid="uuid-101",
                host="main-mini",
                name="Attached",
                status=None,
                harness="antigravity",
                updated_at="2026-12-15T01:10:00Z",
            ),
        )
        events, _ = read_outbox_since(conn, since_seq=0)
        assert len(events) == 1 and events[0].kind == "agent_summary"
        assert "status" not in events[0].payload()
        local = object_of(
            conn.execute("SELECT status FROM local_agent_summary WHERE agent_id=101").fetchone
        )
        assert local == (None,)
        _ = apply_peer_sync_batch(
            conn,
            peer_host="air",
            events=(
                OutboxEvent(
                    seq=1,
                    kind="agent_summary",
                    entity_key="102",
                    payload_json=(
                        '{"agent_id":102,"agent_uuid":"uuid-102","host":"air",'
                        '"name":"PeerAttached","harness":"antigravity","archived":0,'
                        '"updated_at":"2026-12-15T01:10:00Z"}'
                    ),
                    updated_at="2026-12-15T01:10:00Z",
                ),
            ),
            latest_seq=1,
            observed_at="2026-12-15T01:10:01Z",
        )
        rows = {row.agent_id: row for row in read_cluster_agent_summaries(conn)}
        assert rows[101].status is None
        assert rows[102].status is None


def test_read_cluster_agent_summaries_annotates_reachability_and_runs_fast(
    tmp_path: Path,
) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    with host_db_connection(host_db) as conn:
        _ = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(
                agent_id=1,
                agent_uuid="uuid-1",
                host="main-mini",
                name="LocalAgent",
                last_activity_at="2026-12-15T01:20:00Z",
                updated_at="2026-12-15T01:20:00Z",
            ),
        )
        _ = apply_peer_sync_batch(
            conn,
            peer_host="office-mini",
            events=(
                OutboxEvent(
                    seq=1,
                    kind="agent_summary",
                    entity_key="2",
                    payload_json=(
                        '{"agent_id":2,"agent_uuid":"uuid-2","host":"office-mini",'
                        '"name":"PeerOnline","status":"idle","archived":0,'
                        '"last_activity_at":"2026-12-15T01:19:00Z",'
                        '"updated_at":"2026-12-15T01:19:00Z"}'
                    ),
                    updated_at="2026-12-15T01:19:00Z",
                ),
            ),
            latest_seq=1,
            observed_at="2026-12-15T01:20:01Z",
        )
        _ = apply_peer_sync_batch(
            conn,
            peer_host="laptop-air",
            events=(
                OutboxEvent(
                    seq=1,
                    kind="agent_summary",
                    entity_key="3",
                    payload_json=(
                        '{"agent_id":3,"agent_uuid":"uuid-3","host":"laptop-air",'
                        '"name":"PeerOffline","status":"idle","archived":0,'
                        '"last_activity_at":"2026-12-15T01:18:00Z",'
                        '"updated_at":"2026-12-15T01:18:00Z"}'
                    ),
                    updated_at="2026-12-15T01:18:00Z",
                ),
            ),
            latest_seq=1,
            observed_at="2026-12-15T01:18:30Z",
        )
        mark_peer_unreachable(conn, peer_host="laptop-air", observed_at="2026-12-15T01:20:05Z")

        start = time.perf_counter()
        rows = read_cluster_agent_summaries(conn)
        elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert elapsed_ms < 25.0
    by_id = {row.agent_id: row for row in rows}
    assert set(by_id) == {1, 2, 3}
    assert by_id[1].is_local is True and by_id[1].host_reachable is True
    assert by_id[2].is_local is False and by_id[2].host_reachable is True
    assert by_id[3].is_local is False and by_id[3].host_reachable is False


def test_outbox_compaction_preserves_monotonic_seq(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    with host_db_connection(host_db) as conn:
        seq1 = append_sync_event(
            conn,
            kind="attention_span",
            entity_key="span-1",
            payload={
                "span_id": "span-1",
                "client_id": "tab-1",
                "started_at": "2026-12-15T01:00:00Z",
                "ended_at": "2026-12-15T01:01:00Z",
            },
            updated_at="2026-12-15T01:00:00Z",
        )
        seq2 = append_sync_event(
            conn,
            kind="attention_span",
            entity_key="span-1",
            payload={
                "span_id": "span-1",
                "client_id": "tab-1",
                "started_at": "2026-12-15T01:00:00Z",
                "ended_at": "2026-12-15T01:02:00Z",
            },
            updated_at="2026-12-15T01:01:00Z",
        )
        removed = compact_outbox(conn)
        seq3 = append_sync_event(
            conn,
            kind="attention_span",
            entity_key="span-1",
            payload={
                "span_id": "span-1",
                "client_id": "tab-1",
                "started_at": "2026-12-15T01:00:00Z",
                "ended_at": "2026-12-15T01:03:00Z",
            },
            updated_at="2026-12-15T01:02:00Z",
            compact_entity=True,
        )

        assert seq1 < seq2 < seq3
        assert removed == 1
        events, head_seq = read_outbox_since(conn, since_seq=0)
        assert len(events) == 1
        assert events[0].seq == seq3
        assert head_seq == seq3


def test_apply_peer_sync_batch_conflict_resolution_semantics(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    with host_db_connection(host_db) as conn:
        _ = apply_peer_sync_batch(
            conn,
            peer_host="host-a",
            events=(
                OutboxEvent(
                    seq=1,
                    kind="subscription_balance",
                    entity_key="anthropic:default",
                    payload_json=(
                        '{"provider":"anthropic","account":"default","source_host":"host-a",'
                        '"observed_at":"2026-12-15T01:20:00Z","expires_at":"2026-12-15T01:50:00Z",'
                        '"windows_json":"[{\\"name\\":\\"session\\",\\"pct\\":80}]"}'
                    ),
                    updated_at="2026-12-15T01:20:00Z",
                ),
                OutboxEvent(
                    seq=2,
                    kind="attention_span",
                    entity_key="span-1",
                    payload_json=(
                        '{"span_id":"span-1","source_host":"host-a","client_id":"web-1",'
                        '"agent_id":405,"started_at":"2026-12-15T01:00:00Z",'
                        '"ended_at":"2026-12-15T01:05:00Z","updated_at":"2026-12-15T01:05:00Z"}'
                    ),
                    updated_at="2026-12-15T01:05:00Z",
                ),
            ),
            latest_seq=2,
            observed_at="2026-12-15T01:20:01Z",
        )
        _ = apply_peer_sync_batch(
            conn,
            peer_host="host-b",
            events=(
                OutboxEvent(
                    seq=1,
                    kind="subscription_balance",
                    entity_key="anthropic:default",
                    payload_json=(
                        '{"provider":"anthropic","account":"default","source_host":"host-b",'
                        '"observed_at":"2026-12-15T01:10:00Z","expires_at":"2026-12-15T01:40:00Z",'
                        '"windows_json":"[{\\"name\\":\\"session\\",\\"pct\\":10}]"}'
                    ),
                    updated_at="2026-12-15T01:10:00Z",
                ),
                OutboxEvent(
                    seq=2,
                    kind="attention_span",
                    entity_key="span-1",
                    payload_json=(
                        '{"span_id":"span-1","source_host":"host-b","client_id":"web-2",'
                        '"agent_id":999,"started_at":"2026-12-15T01:00:00Z",'
                        '"ended_at":"2026-12-15T01:05:00Z","updated_at":"2026-12-15T01:05:00Z"}'
                    ),
                    updated_at="2026-12-15T01:05:00Z",
                ),
                OutboxEvent(
                    seq=3,
                    kind="attention_span",
                    entity_key="span-2",
                    payload_json=(
                        '{"span_id":"span-2","source_host":"host-b","client_id":"web-2",'
                        '"agent_id":406,"started_at":"2026-12-15T01:06:00Z",'
                        '"ended_at":"2026-12-15T01:12:00Z","updated_at":"2026-12-15T01:12:00Z"}'
                    ),
                    updated_at="2026-12-15T01:12:00Z",
                ),
            ),
            latest_seq=3,
            observed_at="2026-12-15T01:20:02Z",
        )

        bal = object_of(
            conn.execute(
                "SELECT source_host, observed_at FROM subscription_balances WHERE provider='anthropic' AND account='default'"
            ).fetchone
        )
        assert bal == ("host-a", "2026-12-15T01:20:00Z")

        spans = conn.execute(
            "SELECT span_id, source_host FROM operator_attention_spans ORDER BY span_id"
        ).fetchall()
        assert spans == [("span-1", "host-a"), ("span-2", "host-b")]
