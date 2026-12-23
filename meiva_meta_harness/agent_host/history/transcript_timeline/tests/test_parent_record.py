from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.entries import TokenUsage
from base.lm.harness.session.transcript.record_file import (
    RecordFile,
    UnreadRows,
)
from meiva_meta_harness.agent_host.history.transcript_timeline.record.harness import (
    entry_reader,
)
from meiva_meta_harness.agent_host.history.transcript_timeline.tests.support import (
    FIXTURES,
    fixture_text,
    inbound,
    window,
    with_wire_ids,
)

_PROVIDER_FIXTURES = FIXTURES.parents[3]
_AGY_INPUT = "agy-parent"
_CLAUDE_INPUT = "claude-parent"
_CODEX_INPUT = "cid-child-1"


def _parent_sample(harness: str) -> tuple[str, str]:
    match harness:
        case "codex":
            text = (
                _PROVIDER_FIXTURES / "codex/transcript/tests/fixtures/rollout/spawn.jsonl"
            ).read_text()
            return _CODEX_INPUT, text
        case "claude_code":
            text = with_wire_ids(
                fixture_text("subagents"), {"0700001c-0000-4000-8000-07000000001c": _CLAUDE_INPUT}
            )
            return _CLAUDE_INPUT, text
        case "antigravity":
            source = _PROVIDER_FIXTURES / "antigravity/tests/fixtures/subagent_conversation.json"
            sample = object_of(json.loads, source.read_text())
            assert is_object_dict(sample)
            rows = sample["parent_rows"]
            assert is_object_list(rows) and is_object_dict(rows[0])
            content = rows[0]["content"]
            assert isinstance(content, str)
            digest = sha256(_AGY_INPUT.encode()).hexdigest()
            rows[0]["content"] = content.replace(
                "<USER_REQUEST>\n", f"<USER_REQUEST>\n<!-- meiva-input:{digest} -->\n", 1
            )
            return _AGY_INPUT, "".join(json.dumps(row) + "\n" for row in rows)
        case _:
            raise ValueError(harness)


def _record_paths(home: Path, harness: str) -> tuple[Path, Path]:
    match harness:
        case "antigravity":
            log = ".system_generated/logs/transcript_full.jsonl"
            brain = home / ".gemini/antigravity-cli/brain"
            return brain / "parent-conv" / log, brain / "child-conv" / log
        case "claude_code":
            project = home / ".claude/projects/project"
            return project / "main.jsonl", project / "main/subagents/agent-child.jsonl"
        case "codex":
            sessions = home / ".codex/sessions/2026/01/01"
            prefix = "rollout-2026-01-01T00-00-00-"
            return (
                sessions / f"{prefix}00000000-0000-7000-8000-000000000212.jsonl",
                sessions / f"{prefix}00000000-0000-7000-8000-000000000235.jsonl",
            )
        case _:
            raise ValueError(harness)


@pytest.fixture
def watch_record_opens(request: pytest.FixtureRequest) -> Callable[[Path], list[str]]:
    opened: list[str] = []
    watched: set[str] = set()

    def hook(event: str, args: tuple[object, ...]) -> None:
        if event == "open" and isinstance(path := args[0], str) and path in watched:
            opened.append(path)

    sys.addaudithook(hook)
    request.addfinalizer(watched.clear)

    def watch(path: Path) -> list[str]:
        watched.add(str(path))
        return opened

    return watch


@pytest.mark.parametrize(
    ("harness", "tools", "notices", "replies", "reasoning", "usage"),
    [
        ("antigravity", ["invoke_subagent"], 1, 2, 0, 0),
        ("codex", ["command", "spawnAgent"], 1, 1, 0, 4),
        ("claude_code", ["Agent", "Bash", "Agent"], 2, 3, 3, 9),
    ],
)
def test_a_parent_record_reads_without_opening_its_sub_agent_record(
    tmp_path: Path,
    harness: str,
    tools: list[str],
    notices: int,
    replies: int,
    reasoning: int,
    usage: int,
    watch_record_opens: Callable[[Path], list[str]],
) -> None:
    key, text = _parent_sample(harness)
    sent = {key: [inbound(5, "User request")]}
    parent, child = _record_paths(tmp_path, harness)
    parent.parent.mkdir(parents=True)
    parent.write_text(text)
    child.parent.mkdir(parents=True, exist_ok=True)
    child.touch()
    opens = watch_record_opens(child)
    assert child.read_bytes() == b"" and opens == [str(child)]
    opens.clear()
    cold = window(RecordFile(parent), harness=harness, sent=sent).items
    rows = RecordFile(parent).rows_after(0).rows
    entries = entry_reader(harness, UnreadRows()).entries(rows)
    assert sum(isinstance(entry, TokenUsage) for entry in entries) == usage
    assert Counter(p.item.kind for p in cold) == {
        "user_message": 1,
        "tool_call": len(tools),
        "tool_call_output": len(tools),
        "system_note": notices,
        "assistant_message": replies,
        **({"reasoning": reasoning} if reasoning else {}),
    }
    calls = [p for p in cold if p.item.kind == "tool_call"]
    assert [p.item.source for p in calls] == tools
    assert [p.call_id for p in calls] == [
        p.call_id for p in cold if p.item.kind == "tool_call_output"
    ]
    assert opens == []


def _codex_notice_rows() -> tuple[list[str], list[str], str]:
    _, sample = _parent_sample("codex")
    rows = sample.splitlines(keepends=True)
    spawn = next(
        row for row in rows if '"tool":"spawn_agent"' in row and '"receiver_thread_ids"' in row
    )
    notice = next(row for row in rows if '"multi_agent.subagent_notification"' in row)
    first_child = "00000000-0000-7000-8000-000000000235"
    first_call = "exec-00000000-0000-7000-8000-000000000234"
    first_notice = "msg_00000000-0000-7000-8000-000000000241"
    second_call = spawn.replace(first_child, "second-child").replace(first_call, "second-call")
    second_notice = notice.replace(first_child, "second-child").replace(
        first_notice, "second-notice"
    )

    human = object_of(json.loads, notice)
    assert is_object_dict(human)
    payload = human["payload"]
    assert is_object_dict(payload)
    content = payload["content"]
    assert is_object_list(content) and is_object_dict(content[0])
    human_text = content[0]["text"]
    assert isinstance(human_text, str)
    payload["id"] = "human-response"
    payload["internal_chat_message_metadata_passthrough"] = {
        "content_item_kinds": ["user.text"],
        "content_item_metadata": [{"provenance": {"type": "user"}}],
    }
    human_input = {
        **human,
        "type": "event_msg",
        "payload": {
            "type": "item_completed",
            "turn_id": "next-turn",
            "started_at_ms": 1794512900000,
            "item": {
                "type": "UserMessage",
                "id": "human-input",
                "client_id": "human",
                "content": [{"type": "text", "text": human_text}],
            },
        },
    }
    return (
        [second_notice, notice, notice, json.dumps(human) + "\n", json.dumps(human_input) + "\n"],
        [spawn, second_call, second_notice, second_call, notice],
        human_text,
    )


def test_codex_late_spawn_links_name_the_call_of_each_earlier_notice(tmp_path: Path) -> None:
    early, late, human_text = _codex_notice_rows()
    path = tmp_path / "parent.jsonl"
    path.write_text("".join(early + late))

    items = window(
        RecordFile(path), harness="codex", sent={"human": [inbound(5, human_text)]}
    ).items

    notes = sorted((p for p in items if p.item.kind == "system_note"), key=lambda p: p.offset)
    assert [p.call_id for p in notes] == [
        "second-call",
        "exec-00000000-0000-7000-8000-000000000234",
    ]
    assert (
        notes[0].item.payload.replace("second-child", "00000000-0000-7000-8000-000000000235")
        == notes[1].item.payload
    )
    (human,) = [p for p in items if p.item.kind == "user_message"]
    assert human.item.payload == human_text
