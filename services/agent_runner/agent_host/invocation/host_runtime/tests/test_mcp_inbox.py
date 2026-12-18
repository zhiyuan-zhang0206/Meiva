import asyncio
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.agents.inbox.host_write import OperationKey, OriginPrincipal

from ..interactions.external_http import ExternalWatch
from .test_external_mcp_bridge import (
    browser_client,
    mcp_client,
    setup_bridge_app,
    tool_call,
    ui_req,
)

_ROWS = TypeAdapter(list[dict[str, object]])
_IDS = TypeAdapter(list[int])


async def _get_message(client: httpx.AsyncClient, caller: str) -> dict[str, object]:
    result = await tool_call(client, "get_inbox", {"caller": caller})
    assert set(result) == {"agent_uuid", "messages"}
    assert result["agent_uuid"] == caller
    (message,) = _ROWS.validate_python(result["messages"])
    assert set(message) == {
        "id",
        "from_principal",
        "from_alias",
        "content",
        "operation_key",
        "created_at",
        "acked_at",
    }
    return message


async def test_mcp_inbox_human_chat(tmp_path: Path) -> None:
    app, bridge, _ = setup_bridge_app(tmp_path)
    caller = str((await bridge.register_agent("Reader"))["uuid"])
    body = 'Re: question #1 "Ship it?"\n\nThis is free chat.'
    async with browser_client(bridge) as ui:
        _ = await ui_req(
            ui, "POST", f"/api/agents/{caller}/inbox", {"operation_key": "chat", "content": body}
        )
    async with mcp_client(app) as client:
        message = await _get_message(client, caller)
    assert message["content"] == body
    assert message["from_principal"] == "user"


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy-receipt"])
async def test_mcp_inbox_question_reply(tmp_path: Path, legacy: bool) -> None:
    app, bridge, _ = setup_bridge_app(tmp_path)
    caller = str((await bridge.register_agent("Reader"))["uuid"])
    async with mcp_client(app) as client:
        asked = await tool_call(
            client, "ask", {"caller": caller, "questions": [{"title": "Ship it?", "type": "text"}]}
        )
        (question_id,) = _IDS.validate_python(asked["question_ids"])
        async with browser_client(bridge) as ui:
            _ = await ui_req(
                ui,
                "POST",
                f"/api/agents/{caller}/questions/answers",
                {
                    "operation_key": "answer",
                    "answers": {
                        "expected_ids": [question_id],
                        "results": [{"id": question_id, "reply": "yes"}],
                    },
                },
            )
        if legacy:
            with bridge.open_db() as conn:
                _ = conn.execute(
                    "UPDATE external_agent_inbox SET from_principal = 'user' WHERE agent_uuid = ?",
                    (caller,),
                )
        message = await _get_message(client, caller)
    assert message["content"] == (
        "<system_note>\nReply from the human:\n\n"
        f'Re: question #{question_id} "Ship it?"\n\nAnswer: yes\n</system_note>'
    )
    assert message["from_principal"] == "user"


async def test_mcp_inbox_external_peer(tmp_path: Path) -> None:
    app, bridge, _ = setup_bridge_app(tmp_path)
    sender = await bridge.register_agent("Research")
    caller = str((await bridge.register_agent("Reader"))["uuid"])
    async with mcp_client(app) as client:
        _ = await tool_call(
            client,
            "send_message",
            {"caller": sender["uuid"], "to": caller, "content": "Check logs"},
        )
        message = await _get_message(client, caller)
    assert message["content"] == (
        f'<system_note>\nPeer message from agent "Research" #{sender["alias"]} ({sender["uuid"]}):'
        "\n\nCheck logs\n</system_note>"
    )
    assert message["from_principal"] == f"agent:{sender['uuid']}"
    assert message["from_alias"] == sender["alias"]


async def test_explicit_publication_replay_and_inbox_reference(tmp_path: Path) -> None:
    app, bridge, _ = setup_bridge_app(tmp_path)
    agent = await bridge.register_agent("Publisher")
    caller = str(agent["uuid"])
    async with browser_client(bridge) as ui, mcp_client(app) as client:
        display = {
            "caller": caller,
            "content": "MEIVA_DISPLAY_TO_USER\nReady for review",
            "suggestions": ["Approve", "Changes"],
            "inbox_id": 123,
            "operation_key": "publish-1",
        }
        first, replay = await asyncio.gather(
            tool_call(client, "display_to_user", display),
            tool_call(client, "display_to_user", display),
        )
        assert first == replay and first["inbox_id"] is None
        first_notice, replay_notice = bridge.hub.poll_since(caller)
        assert first_notice.event_type == replay_notice.event_type == "agent_reply"
        assert first_notice.payload == replay_notice.payload == first
        entries = await ui_req(ui, "GET", f"/api/agents/{caller}/timeline?order=desc&limit=32")
        (entry,) = _ROWS.validate_python(entries["entries"])
        assert entry["reply"] == "Ready for review"
        assert entry["suggestions"] == ["Approve", "Changes"]
        quote = {
            "source_item_id": f"host-live:{caller}:0:{entry['inbox_id']}:1",
            "role": "assistant",
            "text": "Ready for review",
        }
        _ = await ui_req(
            ui,
            "POST",
            f"/api/agents/{caller}/inbox",
            {"content": "Please ship it", "operation_key": "quote-display", "quote": quote},
        )
        message = await _get_message(client, caller)
        assert "Ready for review" in str(message["content"])
        assert "Please ship it" in str(message["content"])
        _ = await tool_call(
            client,
            "display_to_user",
            {**display, "operation_key": "private", "content": "MEIVA_HIDE_FROM_USER\nPrivate"},
        )
        latest = await tool_call(client, "get_last_message", {"agent": agent["alias"]})
        assert latest["text"] == "Ready for review"


async def test_publication_replay_recovers_unsent_notification(tmp_path: Path) -> None:
    _, bridge, _ = setup_bridge_app(tmp_path)
    caller = str((await bridge.register_agent("Publisher"))["uuid"])
    agent = UUID(caller)
    bridge.external_watch = ExternalWatch("a" * 32)
    with bridge.open_db() as conn:
        _ = bridge.store.update_status(conn, caller, status="running", now=bridge.now_iso())
    first = await bridge.display_to_user(caller, "First reply", operation_key="first")
    (notice,) = bridge.hub.poll_since(caller)
    assert notice.event_type == "agent_reply" and notice.payload == first
    current = bridge.resolve_external(caller)
    assert current is not None and current.status == "online"

    # Reproduce a crash after the publication commits and before the notification is sent.
    with bridge.open_db() as conn:
        committed = bridge.store.display_to_user(
            conn,
            agent_uuid=caller,
            content="Committed reply",
            reply_key="lost",
            now=bridge.now_iso(),
        )
        _ = bridge.store.update_status(conn, caller, status="running", now=bridge.now_iso())
    watch_before = await bridge.external_watch.wait(agent, None)
    assert not bridge.hub.poll_since(caller, after_id=notice.id)

    replay = await bridge.display_to_user(caller, "Committed reply", operation_key="lost")

    (recovered,) = bridge.hub.poll_since(caller, after_id=notice.id)
    assert recovered.event_type == "agent_reply" and recovered.payload == replay
    assert replay["id"] == committed.id
    watch_after = await bridge.external_watch.wait(agent, None)
    assert watch_after.cursor != watch_before.cursor
    current = bridge.resolve_external(caller)
    assert current is not None and current.status == "running"


@pytest.mark.parametrize(
    ("principal", "operation_key", "heading"),
    [
        ("external:mcp", "anonymous", "Peer message from an unidentified agent"),
        (
            "machine-schedule:mini",
            "schedule:node:8:2026-12-18T09:00:00Z",
            "Schedule fire from MMH schedule #8",
        ),
        ("watcher:2", "watch", "Watcher notice from MMH watcher #2"),
        ("system", "shell-bg-complete:5", "Shell notice from MMH shell session #5"),
        ("system:restart", "restart", "Notice from MMH (restart)"),
    ],
    ids=["unidentified-peer", "schedule", "watcher", "shell", "lifecycle"],
)
async def test_mcp_inbox_system_note(
    tmp_path: Path, principal: str, operation_key: str, heading: str
) -> None:
    app, bridge, _ = setup_bridge_app(tmp_path)
    caller = str((await bridge.register_agent("Reader"))["uuid"])
    assert (
        bridge.deliver_to_external(
            UUID(caller), OriginPrincipal(principal), "Inbound body", OperationKey(operation_key)
        )
        is not None
    )
    async with mcp_client(app) as client:
        message = await _get_message(client, caller)
    assert message["content"] == f"<system_note>\n{heading}:\n\nInbound body\n</system_note>"
