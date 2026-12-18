from __future__ import annotations

import json
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from pydantic import TypeAdapter

from base.agents.history.live_timeline import LiveTimelineEntry
from base.api_contracts.agent_contract import Harness
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    ExternalAgentStore,
    WorkStepInput,
    ensure_host_db,
    host_db_connection,
    update_external_runtime_state,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_http import (
    external_timeline_entries,
)

_ROWS = TypeAdapter(list[dict[str, object]])
_LIVE = TypeAdapter(list[LiveTimelineEntry])


def _served(conn: Connection, agent: str) -> list[dict[str, object]]:
    """The external timeline rows, each held to the live timeline contract the web reads."""
    entries, _ = external_timeline_entries(conn, agent)
    _ = _LIVE.validate_json(json.dumps(entries))
    return entries


def _register_external_agent(store: ExternalAgentStore, db_path: Path) -> str:
    ext_uuid = str(UUID(int=901))
    with host_db_connection(db_path) as conn:
        rec = store.claim_identity(
            conn,
            client_name="agy-remote",
            label="Agy Remote",
            harness=Harness.ANTIGRAVITY.value,
            connected_host="workstation-1",
            now="2026-12-15T12:00:00Z",
            allocate_uuid=lambda: ext_uuid,
        )
        conn.commit()
    return rec.uuid


def test_external_timeline_merges_pending_finished_and_unlinked_work_steps(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    ext_uuid = _register_external_agent(store, db_path)

    with host_db_connection(db_path) as conn:
        inbox_item, inserted = store.enqueue_inbox(
            conn,
            agent_uuid=ext_uuid,
            from_principal="user",
            from_alias=None,
            content="Inspect build",
            operation_key="ui-work-1",
            now="2026-12-15T12:00:01Z",
        )
        assert inserted is True
        _ = store.upsert_work_steps(
            conn,
            agent_uuid=ext_uuid,
            turn_key=f"inbox:{inbox_item.id}",
            inbox_id=inbox_item.id,
            display_id=None,
            steps=[
                WorkStepInput(
                    item_id="agy:0:thinking",
                    kind="agent_reasoning",
                    payload="Checking build script",
                    started_at="2026-12-15T12:00:05Z",
                    activity_pending=True,
                ),
                WorkStepInput(
                    item_id="agy:0:call:0",
                    kind="agent_code",
                    payload='run_command({"CommandLine":"pytest"})',
                    source="run_command",
                    started_at="2026-12-15T12:00:06Z",
                    activity_pending=True,
                ),
            ],
            now="2026-12-15T12:00:06Z",
        )
        conn.commit()

        entries_running = _served(conn, ext_uuid)
        assert len(entries_running) == 1
        assert entries_running[0]["status"] == "running"
        running_work = _ROWS.validate_python(entries_running[0]["work_items"])
        assert [w["item_id"] for w in running_work] == ["agy:0:thinking", "agy:0:call:0"]
        assert running_work[0]["activity_pending"] is True

        _ = store.upsert_work_steps(
            conn,
            agent_uuid=ext_uuid,
            turn_key=f"inbox:{inbox_item.id}",
            inbox_id=inbox_item.id,
            display_id=None,
            steps=[
                WorkStepInput(
                    item_id="agy:0:thinking",
                    kind="agent_reasoning",
                    payload="Checking build script",
                    ended_at="2026-12-15T12:00:07Z",
                    activity_pending=False,
                ),
                WorkStepInput(
                    item_id="agy:0:call:0",
                    kind="agent_code",
                    payload='run_command({"CommandLine":"pytest"})',
                    ended_at="2026-12-15T12:00:08Z",
                    activity_pending=False,
                ),
                WorkStepInput(
                    item_id="agy:100:output",
                    kind="code_output",
                    payload="10 passed",
                    started_at="2026-12-15T12:00:08Z",
                    ended_at="2026-12-15T12:00:09Z",
                    activity_pending=False,
                ),
            ],
            now="2026-12-15T12:00:09Z",
        )
        _ = store.ack_inbox(conn, ext_uuid, [inbox_item.id], now="2026-12-15T12:00:09Z")
        _ = store.display_to_user(
            conn,
            agent_uuid=ext_uuid,
            content="Build is green",
            inbox_id=inbox_item.id,
            reply_key="reply-work-1",
            now="2026-12-15T12:00:10Z",
        )
        _ = store.upsert_work_steps(
            conn,
            agent_uuid=ext_uuid,
            turn_key="conv:ide-1:turn:1",
            inbox_id=None,
            display_id=None,
            steps=[
                WorkStepInput(
                    item_id="agy:200:thinking",
                    kind="agent_reasoning",
                    payload="IDE side thought",
                    started_at="2026-12-15T12:01:00Z",
                    ended_at="2026-12-15T12:01:02Z",
                    activity_pending=False,
                )
            ],
            now="2026-12-15T12:01:02Z",
        )
        conn.commit()

        entries_done = _served(conn, ext_uuid)
        assert len(entries_done) == 3
        turn_entry, reply_entry, unlinked_entry = entries_done
        assert turn_entry["status"] == "completed"
        assert [w["item_id"] for w in _ROWS.validate_python(turn_entry["work_items"])] == [
            "agy:0:thinking",
            "agy:0:call:0",
            "agy:100:output",
        ]
        assert reply_entry["reply"] == "Build is green"
        assert unlinked_entry["entry_kind"] == "display_to_user"
        assert unlinked_entry["reply"] is None
        assert _ROWS.validate_python(unlinked_entry["work_items"])[0]["payload"] == (
            "IDE side thought"
        )


def test_acked_inbox_stays_running_while_external_runtime_status_is_running(
    tmp_path: Path,
) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    ext_uuid = _register_external_agent(store, db_path)

    with host_db_connection(db_path) as conn:
        inbox_item, _ = store.enqueue_inbox(
            conn,
            agent_uuid=ext_uuid,
            from_principal="operator",
            from_alias=None,
            content="Run verification",
            operation_key="op-running-test",
            now="2026-12-16T10:00:00Z",
        )
        _ = store.ack_inbox(conn, ext_uuid, [inbox_item.id], now="2026-12-16T10:00:01Z")
        _ = update_external_runtime_state(
            conn,
            store,
            agent_uuid=ext_uuid,
            status="running",
            subagents=None,
            now="2026-12-16T10:00:02Z",
        )
        conn.commit()

        entries_running = _served(conn, ext_uuid)
        assert len(entries_running) == 1
        assert entries_running[0]["status"] == "running"

        _ = update_external_runtime_state(
            conn,
            store,
            agent_uuid=ext_uuid,
            status="online",
            subagents=None,
            now="2026-12-16T10:00:10Z",
        )
        conn.commit()
        entries_done = _served(conn, ext_uuid)
        assert len(entries_done) == 1
        assert entries_done[0]["status"] == "completed"
