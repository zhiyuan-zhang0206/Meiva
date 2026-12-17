from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.inbox.host_write import OperationKeyConflictError
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    build_external_roster_rows,
    ensure_host_db,
    host_db_connection,
    update_external_runtime_state,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_http import (
    ExternalWatch,
    JSONAnswer,
    external_timeline_entries,
    handle_external_http_action,
    wrap_scoped_handler,
)
from services.agent_runner.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from services.agent_runner.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    insert_schedule,
)
from services.agent_runner.external_mcp import EventHub, SubscriptionTarget

_OBJ = TypeAdapter(dict[str, JsonValue])


class _StubBridge:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self.store = ExternalAgentStore()
        self.hub = EventHub(clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC))
        self.external_watch = ExternalWatch("test-incarnation")

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self._db_path, read_only=read_only)

    def now_iso(self) -> str:
        return "2026-12-15T12:05:00Z"

    def resolve_external(self, target: int | str) -> ExternalAgentRecord | None:
        with self.open_db(read_only=True) as conn:
            return self.store.get_by_uuid(conn, str(target))

    def list_targets_for(self, agent_uuid: str) -> tuple[SubscriptionTarget, ...]:
        del agent_uuid
        return ()

    def list_node_roster(self, *, live: bool) -> list[dict[str, object]]:
        with self.open_db(read_only=True) as conn:
            return build_external_roster_rows(self.store, conn, live=live)

    async def set_label(self, agent_uuid: str, label: str) -> dict[str, object]:
        with self.open_db() as conn:
            updated = self.store.update_label(
                conn, agent_uuid=agent_uuid, label=label, now=self.now_iso()
            )
        return {"agent_uuid": updated.uuid, "label": updated.label}


def _passthrough_errors(
    route: Callable[[bytes], Awaitable[JSONAnswer]],
) -> Callable[[bytes], Awaitable[JSONAnswer]]:
    return route


async def test_external_http_chat_view_actions_and_conflicts(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    bridge = _StubBridge(db_path)
    ext_uuid = UUID("0190a000-0000-7000-8000-000000009017")
    with host_db_connection(db_path) as conn:
        _ = bridge.store.claim_identity(
            conn,
            client_name="duet-17",
            label="Duet 17",
            harness="claude_duet",
            connected_host="mini",
            now="2026-12-15T12:00:00Z",
            allocate_uuid=lambda: str(ext_uuid),
        )
        rep = bridge.store.display_to_user(
            conn,
            agent_uuid=str(ext_uuid),
            content="Short 3-row reply",
            reply_key="r1",
            now="2026-12-15T12:01:00Z",
        )
        entries, _ = external_timeline_entries(conn, str(ext_uuid))
        assert entries[0]["publication_id_decimal"] == str(rep.id)
        conn.commit()

    async def fallback(_body: bytes) -> JSONAnswer:
        raise AssertionError("fallback should not be called for external agent")

    handler = wrap_scoped_handler(bridge, fallback, _passthrough_errors)

    async def call(command: dict[str, object]) -> dict[str, JsonValue]:
        body = json.dumps(
            {
                "action": command["action"],
                "agent": str(ext_uuid),
                "generation": 0,
                "values": {"agent": str(ext_uuid), "command": command},
            }
        ).encode()
        status, raw, _ = await handler(body)
        assert status == 200
        return _OBJ.validate_json(raw)

    res = await call(
        {"action": "advance_chat_seen", "operation_key": "op-seen", "up_to_id": str(rep.id)}
    )
    assert res["chat_view"] == {
        "hidden": False,
        "unread": False,
        "seen_id": str(rep.id),
        "manual_unread_revision": None,
    }
    res_mark = await call({"action": "mark_chat_unread", "operation_key": "op-mark"})
    assert res_mark["chat_view"] == {
        "hidden": False,
        "unread": True,
        "seen_id": str(rep.id),
        "manual_unread_revision": "1",
    }
    res_clear = await call(
        {"action": "clear_chat_unread", "operation_key": "op-clear", "observed_revision": "1"}
    )
    assert res_clear["chat_view"] == {
        "hidden": False,
        "unread": False,
        "seen_id": str(rep.id),
        "manual_unread_revision": None,
    }
    res_hide = await call(
        {"action": "set_chat_visibility", "operation_key": "op-hide", "hidden": True}
    )
    assert res_hide["chat_view"] == {
        "hidden": True,
        "unread": False,
        "seen_id": str(rep.id),
        "manual_unread_revision": None,
    }
    with pytest.raises(OperationKeyConflictError):
        _ = await call(
            {"action": "set_chat_visibility", "operation_key": "op-hide", "hidden": False}
        )

    legacy = await handle_external_http_action(bridge, "displays_read", ext_uuid, b"{}")
    assert legacy is not None and legacy[0] == 404


async def test_external_timeline_hides_non_user_displays_and_clears_unread(
    tmp_path: Path,
) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    bridge = _StubBridge(db_path)
    ext_uuid = UUID("0190a000-0000-7000-8000-000000009098")
    with host_db_connection(db_path) as conn:
        _ = bridge.store.claim_identity(
            conn,
            client_name="agy-98",
            label="Antigravity 98",
            harness="antigravity",
            connected_host="mini",
            now="2026-12-16T10:00:00Z",
            allocate_uuid=lambda: str(ext_uuid),
        )
        _ = bridge.store.display_to_user(
            conn,
            agent_uuid=str(ext_uuid),
            content="Visible answer",
            reply_key="r-vis",
            now="2026-12-16T10:01:00Z",
        )
        _ = bridge.store.display_to_user(
            conn,
            agent_uuid=str(ext_uuid),
            content="MEIVA_HIDE_FROM_USER\nInternal note",
            reply_key="r-hide",
            now="2026-12-16T10:02:00Z",
        )
        _ = bridge.store.display_to_user(
            conn,
            agent_uuid=str(ext_uuid),
            content=None,
            reply_key="r-none",
            now="2026-12-16T10:03:00Z",
        )
        entries, _ = external_timeline_entries(conn, str(ext_uuid))
        assert [e["publication_id_decimal"] for e in entries] == ["1", None, None]
        assert [e["reply"] for e in entries] == ["Visible answer", None, None]
        conn.commit()

    async def fallback(_body: bytes) -> JSONAnswer:
        raise AssertionError("fallback should not be called")

    handler = wrap_scoped_handler(bridge, fallback, _passthrough_errors)
    body = json.dumps(
        {
            "action": "advance_chat_seen",
            "agent": str(ext_uuid),
            "generation": 0,
            "values": {
                "agent": str(ext_uuid),
                "command": {
                    "action": "advance_chat_seen",
                    "operation_key": "op-seen-vis",
                    "up_to_id": "1",
                },
            },
        }
    ).encode()
    status, raw, _ = await handler(body)
    assert status == 200
    assert _OBJ.validate_json(raw)["chat_view"] == {
        "hidden": False,
        "unread": False,
        "seen_id": "1",
        "manual_unread_revision": None,
    }


def test_external_roster_projects_answer_questions_and_active_schedules(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    bridge = _StubBridge(db_path)
    ext_uuid = UUID("0190a000-0000-7000-8000-000000009099")
    now_dt = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    with host_db_connection(db_path) as conn:
        _ = bridge.store.claim_identity(
            conn,
            client_name="agy-99",
            label="Antigravity 99",
            harness="antigravity",
            connected_host="mini",
            now="2026-12-16T10:00:00Z",
            allocate_uuid=lambda: str(ext_uuid),
        )
        trigger = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=3600)
        active_id = insert_schedule(
            conn,
            NewSchedule(
                name="nightly-check",
                description=None,
                trigger=trigger,
                action="message",
                timeout_seconds=60,
                next_fire_at=now_dt,
                created_by=None,
                target_agent_uuid=str(ext_uuid),
                message="Run check",
            ),
            now=now_dt,
        )
        _ = insert_schedule(
            conn,
            NewSchedule(
                name="old-check",
                description=None,
                trigger=trigger,
                action="message",
                timeout_seconds=60,
                next_fire_at=None,
                created_by=None,
                target_agent_uuid=str(ext_uuid),
                message="Old",
            ),
            now=now_dt,
        )

    roster = bridge.list_node_roster(live=True)
    assert len(roster) == 1
    row = roster[0]
    assert row["harness"] == "antigravity"
    assert _OBJ.validate_python(row["capabilities"])["answer_questions"] is True
    assert row["active_schedules_count"] == 1
    schedules = TypeAdapter(list[dict[str, JsonValue]]).validate_python(row["active_schedules"])
    assert len(schedules) == 1
    assert schedules[0]["source"] == "platform"
    assert schedules[0]["id"] == active_id
    assert schedules[0]["external_id"] is None
    assert schedules[0]["name"] == "nightly-check"
    assert schedules[0]["trigger_kind"] == "every"


def test_external_roster_projects_running_status_and_subagents(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    bridge = _StubBridge(db_path)
    ext_uuid = UUID("0190a000-0000-7000-8000-000000009098")
    duet_uuid = UUID("0190a000-0000-7000-8000-000000009097")
    with host_db_connection(db_path) as conn:
        _ = bridge.store.claim_identity(
            conn,
            client_name="agy-18",
            label="Antigravity 18",
            harness="antigravity",
            connected_host="macbook-air",
            now="2026-12-16T10:00:00Z",
            allocate_uuid=lambda: str(ext_uuid),
        )
        _ = bridge.store.claim_identity(
            conn,
            client_name="claude-duet",
            label="Claude Duet",
            harness="claude_duet",
            connected_host="macbook-air",
            now="2026-12-16T10:00:00Z",
            allocate_uuid=lambda: str(duet_uuid),
        )
        _ = update_external_runtime_state(
            conn,
            bridge.store,
            agent_uuid=str(ext_uuid),
            status="running",
            subagents=[
                {
                    "external_id": "child-1",
                    "label": "Diff Reviewer",
                    "status": "running",
                    "started_at": "2026-12-16T10:00:01Z",
                    "last_active_at": "2026-12-16T10:00:05Z",
                    "active_workers_count": 2,
                }
            ],
            now="2026-12-16T10:00:05Z",
        )
        conn.commit()

    roster = {row["agent"]: row for row in bridge.list_node_roster(live=True)}
    agy_row = roster[str(ext_uuid)]
    assert agy_row["status"] == "running"
    assert agy_row["active_workers_count"] == 1
    subs = TypeAdapter(list[dict[str, JsonValue]]).validate_python(agy_row["subagents"])
    assert len(subs) == 1
    assert subs[0]["external_id"] == "child-1"
    assert subs[0]["source"] == "harness"
    assert subs[0]["harness"] == "antigravity"
    assert subs[0]["status"] == "running"
    assert subs[0]["active_workers_count"] == 2
    assert "subagents" not in roster[str(duet_uuid)]


async def test_operator_label_of_an_external_agent_is_stored_and_cleared(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    bridge = _StubBridge(db_path)
    ext_uuid = UUID("0190a000-0000-7000-8000-000000009018")
    with host_db_connection(db_path) as conn:
        _ = bridge.store.claim_identity(
            conn,
            client_name="codex-18",
            label="Codex 18",
            harness="codex",
            connected_host="mini",
            now="2026-12-15T12:00:00Z",
            allocate_uuid=lambda: str(ext_uuid),
        )

    async def label(text: str) -> tuple[int, dict[str, JsonValue]]:
        body = json.dumps({"agent": str(ext_uuid), "label": text}).encode()
        answer = await handle_external_http_action(bridge, "label", ext_uuid, body)
        assert answer is not None
        return answer[0], _OBJ.validate_json(answer[1])

    assert await label("  Reviewer  ") == (200, {"agent": str(ext_uuid), "label": "Reviewer"})
    assert [row["label"] for row in bridge.list_node_roster(live=True)] == ["Reviewer"]
    assert await label("") == (200, {"agent": str(ext_uuid), "label": None})
    assert [row["label"] for row in bridge.list_node_roster(live=True)] == [None]
