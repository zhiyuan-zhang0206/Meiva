from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter

from services.agent_runner.agent_host.invocation.host_runtime.host_db.external_agents import (
    ExternalAgentStore,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.external_runtime_state import (
    project_external_subagents,
    update_external_runtime_state,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.external_work_steps import (
    WorkStepInput,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.outbox import (
    apply_peer_sync_batch,
    read_outbox_since,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.schema import (
    HOST_SCHEMA_VERSION,
)


def _seed_v4_db(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        _ = conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL) STRICT"
        )
        _ = conn.execute(
            """
            CREATE TABLE external_agent_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_uuid TEXT NOT NULL,
                inbox_id INTEGER,
                content TEXT NOT NULL,
                reply_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                suggestions_json TEXT NOT NULL DEFAULT '[]',
                read_at TEXT
            ) STRICT
            """
        )
        _ = conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (4, '2026-12-10T00:00:00Z')"
        )
        conn.commit()


def test_v4_to_v5_migration_and_work_steps_upsert_idempotent(tmp_path: Path) -> None:
    state_dir = tmp_path / "v4_state"
    state_dir.mkdir()
    db_path = state_dir / "host.db"
    _seed_v4_db(db_path)

    assert HOST_SCHEMA_VERSION == 16
    _ = ensure_host_db(state_dir, applied_at="2026-12-15T12:00:00Z")

    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009040"))
    store = ExternalAgentStore()
    with host_db_connection(db_path) as conn:
        first = store.upsert_work_steps(
            conn,
            agent_uuid=agent_uuid,
            turn_key="inbox:1",
            inbox_id=1,
            steps=[
                WorkStepInput(
                    item_id="agy:0:thinking",
                    kind="agent_reasoning",
                    payload="Planning fix",
                    started_at="2026-12-15T12:00:01+00:00",
                    activity_pending=True,
                ),
                WorkStepInput(
                    item_id="agy:0:call:0",
                    kind="agent_code",
                    payload='read_file({"Path":"a.py"})',
                    source="read_file",
                    started_at="2026-12-15T12:00:02Z",
                    activity_pending=True,
                ),
            ],
            now="2026-12-15T12:00:02Z",
        )
        assert len(first) == 2
        assert first[0].activity_pending is True

        second = store.upsert_work_steps(
            conn,
            agent_uuid=agent_uuid,
            turn_key="inbox:1",
            steps=[
                WorkStepInput(
                    item_id="agy:0:thinking",
                    kind="agent_reasoning",
                    payload="Planning fix (done)",
                    ended_at="2026-12-15T12:00:03Z",
                    activity_pending=False,
                ),
            ],
            now="2026-12-15T12:00:03Z",
        )
        assert len(second) == 1
        assert second[0].id == first[0].id
        assert second[0].inbox_id == 1
        assert second[0].started_at == "2026-12-15T12:00:01Z"
        assert second[0].ended_at == "2026-12-15T12:00:03Z"
        assert second[0].activity_pending is False

        listed = store.list_work_steps(conn, agent_uuid, turn_key="inbox:1")
        assert [item.item_id for item in listed] == ["agy:0:thinking", "agy:0:call:0"]
        assert listed[0].payload == "Planning fix (done)"


def test_work_steps_peer_sync_convergence(tmp_path: Path) -> None:
    db_a = ensure_host_db(tmp_path / "mini" / "state")
    db_b = ensure_host_db(tmp_path / "air" / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009041"))

    with host_db_connection(db_a) as conn_a:
        _ = store.upsert_work_steps(
            conn_a,
            agent_uuid=agent_uuid,
            turn_key="conv:1:turn:1",
            steps=[
                WorkStepInput(
                    item_id="s1",
                    kind="code_output",
                    payload="exit 0",
                    started_at="2026-12-15T12:01:00Z",
                    ended_at="2026-12-15T12:01:01Z",
                    activity_pending=False,
                )
            ],
            now="2026-12-15T12:01:01Z",
        )
        events, _ = read_outbox_since(conn_a, since_seq=0)

    with host_db_connection(db_b) as conn_b:
        applied = apply_peer_sync_batch(
            conn_b,
            peer_host="mini",
            events=events,
            latest_seq=0,
            observed_at="2026-12-15T12:01:05Z",
        )
        assert applied == len(events)
        synced = store.list_work_steps(conn_b, agent_uuid)
        assert len(synced) == 1
        assert synced[0].payload == "exit 0"
        assert synced[0].turn_key == "conv:1:turn:1"


def test_runtime_state_and_subagents_peer_sync_convergence(tmp_path: Path) -> None:
    db_a = ensure_host_db(tmp_path / "mini" / "state")
    db_b = ensure_host_db(tmp_path / "air" / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009042"))

    with host_db_connection(db_a) as conn_a:
        _ = store.claim_identity(
            conn_a,
            client_name="agy-runtime-peer",
            label="Agy 18",
            harness="antigravity",
            connected_host="mini",
            now="2026-12-16T10:00:00Z",
            allocate_uuid=lambda: agent_uuid,
        )
        updated = update_external_runtime_state(
            conn_a,
            store,
            agent_uuid=agent_uuid,
            status="running",
            subagents=[
                {
                    "external_id": "sub-active",
                    "label": "Researcher",
                    "status": "running",
                    "started_at": "2026-12-16T10:00:01Z",
                    "last_active_at": "2026-12-16T10:00:05Z",
                    "active_workers_count": 1,
                },
                {
                    "external_id": "sub-finished",
                    "label": "Done helper",
                    "status": "idling",
                    "active_workers_count": 0,
                },
            ],
            now="2026-12-16T10:00:05Z",
        )
        has_subs, projected = project_external_subagents(updated)
        assert has_subs is True
        assert [row["external_id"] for row in projected] == ["sub-active"]
        assert projected[0]["harness"] == "antigravity"
        assert projected[0]["source"] == "harness"
        assert projected[0]["active_workers_count"] == 1
        events, _ = read_outbox_since(conn_a, since_seq=0)

    with host_db_connection(db_b) as conn_b:
        applied = apply_peer_sync_batch(
            conn_b,
            peer_host="mini",
            events=events,
            latest_seq=0,
            observed_at="2026-12-16T10:00:06Z",
        )
        assert applied == len(events)
        synced = store.get_by_uuid(conn_b, agent_uuid)
        assert synced is not None
        assert synced.status == "running"
        has_synced_subs, synced_subs = project_external_subagents(synced)
        assert has_synced_subs is True
        assert [row["external_id"] for row in synced_subs] == ["sub-active"]

    with host_db_connection(db_a) as conn_a:
        cleared = update_external_runtime_state(
            conn_a,
            store,
            agent_uuid=agent_uuid,
            status="online",
            subagents=[],
            now="2026-12-16T10:00:20Z",
        )
        has_after, after_subs = project_external_subagents(cleared)
        assert has_after is True
        assert after_subs == []
        assert cleared.status == "online"


_PAYLOAD = TypeAdapter(dict[str, object])


# meiva:note
# The 2026-12-18 leak, through the external agent's door: a reported `code_output` step carrying a
# `launchctl print` line must reach host.db and the peer sync outbox without the token's body.
# The body is a repeated fixture word, built here so no credential-shaped literal is in the source.
def test_a_reported_work_step_is_stored_and_synced_without_its_credential(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009041"))
    body = "fixtureFAKE0" * 8
    output = f'\t\t"CLAUDE_CODE_OAUTH_TOKEN" => "sk-ant-oat01-{body}"\n\t\t"PATH" => "/usr/bin"'
    masked = '\t\t"CLAUDE_CODE_OAUTH_TOKEN" => "***"\n\t\t"PATH" => "/usr/bin"'

    with host_db_connection(db_path) as conn:
        stored = store.upsert_work_steps(
            conn,
            agent_uuid=agent_uuid,
            turn_key="inbox:1",
            inbox_id=1,
            steps=[WorkStepInput(item_id="call:0:output", kind="code_output", payload=output)],
            now="2026-12-18T10:00:00Z",
        )
        listed = store.list_work_steps(conn, agent_uuid, turn_key="inbox:1")
        events, _ = read_outbox_since(conn, since_seq=0)

    assert [step.payload for step in stored] == [masked]
    assert [step.payload for step in listed] == [masked]
    synced = [
        _PAYLOAD.validate_json(event.payload_json)["payload"]
        for event in events
        if event.kind == "external_work_step"
    ]
    assert synced == [masked]
    assert all(body not in event.payload_json for event in events)
