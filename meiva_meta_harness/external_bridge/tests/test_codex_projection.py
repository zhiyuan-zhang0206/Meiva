from __future__ import annotations

import base64
import json
from io import BytesIO
from pathlib import Path
from uuid import UUID

from PIL import Image

from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBinding,
    BridgeProjection,
    BridgeUsage,
)
from base.api_contracts.harness.arp.events import InputInContext
from base.lm.harness.codex.desktop import DesktopTurn
from base.lm.harness.codex.frames import JsonObject
from base.lm.harness.session.transcript.projection import COMPACTION_MARKER
from meiva_meta_harness.external_bridge.core.codex_projection import (
    project_frame,
    project_token_usage,
    project_turn,
)
from meiva_meta_harness.external_bridge.core.codex_state import open_codex_state

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000010"),
    binding_id="d" * 32,
    generation=1,
    provider="codex",
    native_session_id="thread-proj",
)


def _tiny_png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (2, 2), (10, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_reasoning_streams_and_finalizes_with_authoritative_timing(tmp_path: Path) -> None:
    state = open_codex_state(tmp_path / "codex.db", _BINDING, darwin=False)
    with state.edit() as edit:
        project_frame(
            edit,
            (
                "item/started",
                {
                    "turnId": "t1",
                    "startedAtMs": 1_700_000_000_000,
                    "item": {"type": "reasoning", "id": "rs-1", "summary": [], "content": []},
                },
            ),
            thread_id="thread-proj",
        )
        project_frame(
            edit,
            (
                "item/reasoning/summaryTextDelta",
                {"turnId": "t1", "itemId": "rs-1", "delta": "Checking ", "summaryIndex": 0},
            ),
            thread_id="thread-proj",
        )
        project_frame(
            edit,
            (
                "item/reasoning/textDelta",
                {"turnId": "t1", "itemId": "rs-1", "delta": "facts", "contentIndex": 0},
            ),
            thread_id="thread-proj",
        )
        project_frame(
            edit,
            (
                "item/completed",
                {
                    "turnId": "t1",
                    "completedAtMs": 1_700_000_005_000,
                    "item": {
                        "type": "reasoning",
                        "id": "rs-1",
                        "summary": ["Checked all facts."],
                        "content": [],
                    },
                },
            ),
            thread_id="thread-proj",
        )
        # Empty encrypted reasoning from history with no prior item/started is skipped.
        project_turn(
            edit,
            DesktopTurn.model_validate(
                {
                    "id": "t2",
                    "status": "completed",
                    "items": [
                        {"type": "reasoning", "id": "rs-empty", "summary": [], "content": []}
                    ],
                }
            ),
            thread_id="thread-proj",
        )
        projections = [p for p in edit.payloads if isinstance(p, BridgeProjection)]

    assert [p.provider_item_id for p in projections] == ["rs-1", "rs-1", "rs-1", "rs-1"]
    assert projections[0].item.activity_pending is True
    assert projections[0].item.started_at == "2023-11-14T22:13:20+00:00"
    assert projections[0].item.ended_at is None
    assert projections[2].item.payload == "Checking facts"
    assert projections[2].item.activity_pending is True
    final = projections[3].item
    assert final.kind == "reasoning"
    assert final.payload == "Checked all facts."
    assert final.activity_pending is None
    assert final.started_at == "2023-11-14T22:13:20+00:00"
    assert final.ended_at == "2023-11-14T22:13:25+00:00"


def _projections(payloads: list[object]) -> list[BridgeProjection]:
    return [p for p in payloads if isinstance(p, BridgeProjection)]


def _in_context_events(payloads: list[object]) -> list[InputInContext]:
    return [
        p.event
        for p in payloads
        if isinstance(p, BridgeArp) and isinstance(p.event, InputInContext)
    ]


def _sample_tools_turn(image_path: str) -> DesktopTurn:
    return DesktopTurn.model_validate(
        {
            "id": "t2",
            "status": "completed",
            "items": [
                {
                    "type": "fileChange",
                    "id": "fc-1",
                    "status": "completed",
                    "changes": [{"path": "a.py", "kind": "update", "diff": "+1"}],
                    "completedAtMs": 1_700_000_020_000,
                    "durationMs": 2000,
                },
                {
                    "type": "mcpToolCall",
                    "id": "mcp-1",
                    "server": "docs",
                    "tool": "search",
                    "arguments": {"q": "codex"},
                    "status": "failed",
                    "error": {"message": "boom"},
                },
                {
                    "type": "dynamicToolCall",
                    "id": "dyn-1",
                    "tool": "lookup",
                    "arguments": {"id": 1},
                    "status": "completed",
                    "success": True,
                    "contentItems": [{"text": "ok"}],
                },
                {
                    "type": "collabAgentToolCall",
                    "id": "col-1",
                    "tool": "spawnAgent",
                    "status": "completed",
                    "senderThreadId": "thread-proj",
                    "receiverThreadIds": ["child-1"],
                    "agentsStates": {"child-1": {"status": "pendingInit"}},
                    "prompt": "do work",
                },
                {
                    "type": "webSearch",
                    "id": "ws-1",
                    "query": "meiva",
                    "results": [{"title": "Meiva"}],
                },
                {"type": "imageView", "id": "iv-1", "path": image_path},
                {"type": "sleep", "id": "sl-1", "durationMs": 500},
                {"type": "contextCompaction", "id": "cc-1"},
            ],
        }
    )


def _assert_command_and_history_tools(by_id: dict[str, object]) -> None:
    expected_sources = {
        "cmd-1:call": "command",
        "fc-1:call": "patch",
        "mcp-1:call": "mcp:docs/search",
        "dyn-1:call": "lookup",
        "col-1:call": "spawnAgent",
        "ws-1:call": "web_search",
        "iv-1:call": "view_image",
    }
    for key, source in expected_sources.items():
        item = by_id[key]
        assert isinstance(item, BridgeProjection)
        assert item.item.source == source


def _assert_timing_and_compaction(by_id: dict[str, object]) -> None:
    items = {k: v.item for k, v in by_id.items() if isinstance(v, BridgeProjection)}
    assert (
        items["cmd-1:call"].kind,
        items["cmd-1:call"].activity_pending,
        items["cmd-1:call"].started_at,
        items["cmd-1:output"].kind,
        items["cmd-1:output"].ended_at,
        items["fc-1:output"].started_at,
        items["fc-1:output"].ended_at,
        items["mcp-1:output"].started_at,
        json.loads(items["sl-1:call"].payload),
        items["cc-1"].kind,
        items["cc-1"].note_type,
        items["cc-1"].payload,
    ) == (
        "tool_call",
        None,
        "2023-11-14T22:13:30+00:00",
        "tool_call_output",
        None,
        "2023-11-14T22:13:38+00:00",
        "2023-11-14T22:13:40+00:00",
        None,
        {"durationMs": 500},
        "system_note",
        "compact_summary",
        COMPACTION_MARKER,
    )


def test_tools_compaction_and_timing_fallbacks(tmp_path: Path) -> None:
    state = open_codex_state(tmp_path / "codex.db", _BINDING, darwin=False)
    with state.edit() as edit:
        project_frame(
            edit,
            (
                "item/started",
                {
                    "turnId": "t1",
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-1",
                        "command": "echo hi",
                        "cwd": "/repo",
                        "status": "inProgress",
                    },
                },
            ),
            thread_id="thread-proj",
            clock=lambda: 1_700_000_010.0,
        )
        project_frame(
            edit,
            (
                "item/completed",
                {
                    "turnId": "t1",
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-1",
                        "command": "echo hi",
                        "cwd": "/repo",
                        "status": "completed",
                        "exitCode": 0,
                        "aggregatedOutput": "hi\n",
                        "completedAtMs": 1_700_000_009_000,
                    },
                },
            ),
            thread_id="thread-proj",
        )
        project_turn(edit, _sample_tools_turn(str(tmp_path / "a.png")), thread_id="thread-proj")
        by_proj: dict[str, object] = {
            p.provider_item_id: p for p in _projections(list(edit.payloads))
        }

    _assert_command_and_history_tools(by_proj)
    _assert_timing_and_compaction(by_proj)


def test_user_message_holds_until_completed_and_projects_images(tmp_path: Path) -> None:
    png = _tiny_png_bytes()
    data_uri = f"data:image/png;base64,{base64.b64encode(png).decode('ascii')}"
    local_img = tmp_path / "shot.png"
    _ = local_img.write_bytes(png)

    state = open_codex_state(tmp_path / "codex.db", _BINDING, darwin=False)
    native = state.record("op-1", "key-1", None)
    with state.edit() as edit:
        edit.receive(native, "t1")
        edit.payloads.clear()
        project_frame(
            edit,
            (
                "item/started",
                {
                    "turnId": "t1",
                    "item": {
                        "type": "userMessage",
                        "id": "u1",
                        "clientId": "key-1",
                        "content": [{"type": "text", "text": "Look"}],
                    },
                },
            ),
            thread_id="thread-proj",
        )
        assert not _projections(list(edit.payloads))
        assert not _in_context_events(list(edit.payloads))
        project_frame(
            edit,
            (
                "item/completed",
                {
                    "turnId": "t1",
                    "completedAtMs": 1_700_000_002_000,
                    "item": {
                        "type": "userMessage",
                        "id": "u1",
                        "clientId": "key-1",
                        "content": [
                            {"type": "image", "image_url": data_uri},
                            {"type": "localImage", "path": str(local_img)},
                        ],
                    },
                },
            ),
            thread_id="thread-proj",
        )
        projections = _projections(list(edit.payloads))
        in_ctx = _in_context_events(list(edit.payloads))

    assert len(in_ctx) == 1 and in_ctx[0].key == "op-1"
    assert len(projections) == 1
    item = projections[0].item
    assert item.kind == "user_message"
    assert item.source == "bridge"
    assert item.payload == ""
    assert item.started_at is None and item.ended_at is None
    assert item.images == [data_uri, data_uri]
    assert item.image_dimensions is not None and len(item.image_dimensions) == 2


def test_project_token_usage_skips_zeros_and_duplicate_totals(tmp_path: Path) -> None:
    state = open_codex_state(tmp_path / "codex.db", _BINDING, darwin=False)
    with state.edit() as edit:
        project_token_usage(
            edit,
            {
                "turnId": "t1",
                "tokenUsage": {
                    "last": {"inputTokens": 0, "outputTokens": 0},
                    "total": {"inputTokens": 0, "outputTokens": 0},
                },
            },
            thread_id="thread-proj",
            model="gpt-5.6-luna",
            clock=lambda: 1_700_000_000.0,
        )
        first: JsonObject = {
            "turnId": "t1",
            "tokenUsage": {
                "last": {
                    "inputTokens": 1000,
                    "cachedInputTokens": 400,
                    "cacheWriteInputTokens": 50,
                    "outputTokens": 80,
                    "reasoningOutputTokens": 20,
                },
                "total": {
                    "inputTokens": 1000,
                    "cachedInputTokens": 400,
                    "cacheWriteInputTokens": 50,
                    "outputTokens": 80,
                    "reasoningOutputTokens": 20,
                },
            },
        }
        project_token_usage(
            edit,
            first,
            thread_id="thread-proj",
            model="gpt-5.6-luna",
            clock=lambda: 1_700_000_001.0,
        )
        project_token_usage(
            edit,
            first,
            thread_id="thread-proj",
            model="gpt-5.6-luna",
            clock=lambda: 1_700_000_002.0,
        )
        usages = [p for p in edit.payloads if isinstance(p, BridgeUsage)]

    assert len(usages) == 1
    assert usages[0].call_id == "codex:thread-proj:t1:step:1"
    assert usages[0].model == "gpt-5.6-luna"
    assert usages[0].input_tokens == 1000
    assert usages[0].cache_read_tokens == 400
    assert usages[0].output_tokens == 80
    assert usages[0].reasoning_tokens == 20
    assert usages[0].cache_write_5m + usages[0].cache_write_1h + usages[0].cache_write_30m == 50
