from __future__ import annotations

import json
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    WorkStepInput,
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_http import (
    ExternalWatch,
    handle_external_http_action,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.quote_admission import (
    format_external_inbox_content,
)
from services.agent_runner.external_mcp import EventHub, SubscriptionTarget


@dataclass(slots=True)
class _FakeBridge:
    db_path: Path
    store: ExternalAgentStore = field(default_factory=ExternalAgentStore)
    hub: EventHub = field(
        default_factory=lambda: EventHub(clock=lambda: datetime(2026, 12, 16, 1, 0, tzinfo=UTC))
    )
    external_watch: ExternalWatch = field(default_factory=lambda: ExternalWatch("test-quote"))

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.db_path, read_only=read_only, darwin=False)

    def now_iso(self) -> str:
        return "2026-12-16T01:00:00Z"

    def resolve_external(self, target: int | str) -> ExternalAgentRecord | None:
        with self.open_db(read_only=True) as conn:
            return (
                self.store.get_by_alias(conn, target)
                if isinstance(target, int)
                else self.store.get_by_uuid(conn, target)
            )

    def list_targets_for(self, agent_uuid: str) -> tuple[SubscriptionTarget, ...]:
        _ = agent_uuid
        return ()

    def list_node_roster(self, *, live: bool) -> list[dict[str, object]]:
        _ = live
        return []

    async def set_label(self, agent_uuid: str, label: str) -> dict[str, object]:
        with self.open_db() as conn:
            updated = self.store.update_label(
                conn, agent_uuid=agent_uuid, label=label, now=self.now_iso()
            )
        return {"agent_uuid": updated.uuid, "label": updated.label}


def _parse_json(raw: bytes) -> dict[str, object]:
    decoded = object_of(json.loads, raw)
    assert is_object_dict(decoded)
    return decoded


def _seed_external_agent(tmp_path: Path) -> tuple[_FakeBridge, UUID]:
    db_path = ensure_host_db(tmp_path / "state")
    bridge = _FakeBridge(db_path=db_path)
    agent_uuid = UUID("0190a000-0000-7000-8000-000000000017")
    with bridge.open_db() as conn:
        _ = bridge.store.claim_identity(
            conn,
            client_name="duet-quote",
            label="Duet",
            harness="claude_duet",
            connected_host="mini",
            now="2026-12-16T00:00:00Z",
            allocate_uuid=lambda: str(agent_uuid),
            used_aliases=set(),
        )
        _ = bridge.store.display_to_user(
            conn,
            agent_uuid=str(agent_uuid),
            content="Original assistant reply",
            now="2026-12-16T00:01:00Z",
            reply_key="reply-1",
        )
        _ = bridge.store.upsert_work_steps(
            conn,
            agent_uuid=str(agent_uuid),
            turn_key="display:1",
            steps=(WorkStepInput(item_id="step-1", kind="agent_code", payload="run_check()"),),
            now="2026-12-16T00:01:05Z",
            display_id=1,
        )
    return bridge, agent_uuid


async def test_external_http_quote_roundtrip_and_mcp_inbox_formatting(tmp_path: Path) -> None:
    bridge, agent_uuid = _seed_external_agent(tmp_path)
    reply_quote = {
        "source_item_id": f"host-live:{agent_uuid}:0:1:1",
        "role": "assistant",
        "text": "Original assistant reply",
    }
    work_quote = {
        "source_item_id": f"host-live:{agent_uuid}:0:1:work:step-1",
        "role": "assistant",
        "text": "run_check()",
    }

    ans_reply = await handle_external_http_action(
        bridge,
        "send",
        agent_uuid,
        json.dumps(
            {
                "agent": str(agent_uuid),
                "operation_key": "ext-quote-ok-1",
                "content": "Clarify this reply",
                "quote": reply_quote,
            }
        ).encode(),
    )
    assert ans_reply is not None and ans_reply[0] == 200

    ans_work = await handle_external_http_action(
        bridge,
        "send",
        agent_uuid,
        json.dumps(
            {
                "agent": str(agent_uuid),
                "operation_key": "ext-quote-ok-2",
                "content": "Explain this step",
                "quote": work_quote,
            }
        ).encode(),
    )
    assert ans_work is not None and ans_work[0] == 200

    tl_ans = await handle_external_http_action(
        bridge,
        "timeline",
        agent_uuid,
        json.dumps({"agent": str(agent_uuid), "order": "asc"}).encode(),
    )
    assert tl_ans is not None and tl_ans[0] == 200
    entries = _parse_json(tl_ans[1])["entries"]
    assert is_object_list(entries)
    quoted = [row for row in entries if is_object_dict(row) and row.get("quote") is not None]
    assert [(row["input"], row["quote"]) for row in quoted] == [
        ("Clarify this reply", reply_quote),
        ("Explain this step", work_quote),
    ]

    with bridge.open_db(read_only=True) as conn:
        inbox_items = bridge.store.read_inbox(conn, str(agent_uuid), unread_only=True)
    formatted = format_external_inbox_content(inbox_items[0].content, inbox_items[0].quote_json)
    assert "Selected text supplied by the user as context" in formatted
    assert "Original assistant reply" in formatted
    assert "Clarify this reply" in formatted


async def test_external_http_quote_rejects_foreign_or_missing_source(tmp_path: Path) -> None:
    bridge, agent_uuid = _seed_external_agent(tmp_path)
    bad = await handle_external_http_action(
        bridge,
        "send",
        agent_uuid,
        json.dumps(
            {
                "agent": str(agent_uuid),
                "operation_key": "ext-quote-bad-1",
                "content": "Should fail",
                "quote": {
                    "source_item_id": "host-live:0190a000-0000-7000-8000-000000000099:0:1:1",
                    "role": "assistant",
                    "text": "Original assistant reply",
                },
            }
        ).encode(),
    )
    assert bad is not None and bad[0] == 409
    assert _parse_json(bad[1])["code"] == "quote_unavailable"
