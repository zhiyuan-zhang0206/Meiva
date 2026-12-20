from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

import pytest
import zstandard

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.history.transcript_timeline.items import format_tool_use
from meiva_meta_harness.agent_host.history.transcript_timeline.project import (
    ProjectedItem,
    RecordProjector,
)
from meiva_meta_harness.agent_host.history.transcript_timeline.record.harness import (
    entry_reader,
    record_file,
)
from meiva_meta_harness.agent_host.history.transcript_timeline.record.harness import (
    wire_id as harness_wire_id,
)
from meiva_meta_harness.agent_host.history.transcript_timeline.tests.support import (
    FIXTURES,
    POLICY,
    fixture_text,
    generation,
    inbound,
    window,
    with_wire_ids,
)
from meiva_meta_harness.harness.claude.transcript.window import EntryParser, wire_id
from meiva_meta_harness.harness.session.transcript.entries import TokenUsage
from meiva_meta_harness.harness.session.transcript.record_file import (
    RecordFile,
    UnreadRows,
    ZstdRecordFile,
)


# meiva:note
# What a live reader keeps: the file's offset, the parser and the projector, nothing else.
class Follower:
    def __init__(self, file: RecordFile, harness: str = "claude_code") -> None:
        self.file = file
        self.at = 0
        self.parser = entry_reader(harness, UnreadRows())
        self.projector = RecordProjector(
            policy=POLICY,
            render_tool=format_tool_use,
            wire_id=lambda key: harness_wire_id(harness, key),
        )
        self.shown: dict[str, ProjectedItem] = {}
        self.reads: list[int] = []

    def read(self) -> None:
        before = self.file.bytes_read
        block = self.file.rows_after(self.at)
        self.at = block.end
        projected = self.projector.feed(
            self.parser.entries(block.rows), tail=True, release_held=False
        )
        for item in projected.items:
            self.shown[item.item.item_id] = item
        self.reads.append(self.file.bytes_read - before)


def _grow(path: Path, lines: list[str]) -> None:
    with path.open("a") as handle:
        handle.write("".join(lines))


def _dump(items: list[ProjectedItem]) -> list[dict[str, object]]:
    return [item.item.model_dump() for item in sorted(items, key=lambda it: it.offset)]


def test_reading_the_file_as_it_grows_gives_the_items_a_cold_read_gives(tmp_path: Path) -> None:
    lines = [
        *fixture_text("basic").splitlines(keepends=True),
        *(
            line
            for i in range(1, 6)
            for line in generation(fixture_text("basic"), i).splitlines(keepends=True)
        ),
    ]
    path = tmp_path / "grow.jsonl"
    path.write_text("")
    follower = Follower(RecordFile(path))
    follower.projector.register("k1", [inbound(5)])
    for start in range(0, len(lines), 4):
        _grow(path, lines[start : start + 4])
        follower.read()
    cold = window(RecordFile(path), sent={"k1": [inbound(5)]}).items
    assert _dump(list(follower.shown.values())) == _dump(list(cold))


def test_a_running_call_is_settled_by_the_read_that_finds_its_result(tmp_path: Path) -> None:
    lines = fixture_text("basic").splitlines(keepends=True)
    call_at = next(i for i, line in enumerate(lines) if '"type":"tool_use"' in line)
    path = tmp_path / "call.jsonl"
    path.write_text("")
    follower = Follower(RecordFile(path))
    _grow(path, lines[: call_at + 1])
    follower.read()
    running = next(i for i in follower.shown.values() if i.is_call)
    assert running.item.activity_pending is True
    _grow(path, lines[call_at + 1 :])
    follower.read()
    settled = follower.shown[running.item.item_id]
    assert settled.item.activity_pending is None
    assert settled.item.item_id == running.item.item_id


def test_a_read_in_a_long_turn_costs_the_new_bytes_not_the_turn(tmp_path: Path) -> None:
    lines = fixture_text("basic").splitlines(keepends=True)
    call_at = next(i for i, line in enumerate(lines) if '"type":"tool_use"' in line)
    pair = lines[call_at : call_at + 2]
    path = tmp_path / "long.jsonl"
    path.write_text("")
    follower = Follower(RecordFile(path))
    _grow(path, lines[:call_at])
    follower.read()
    for step in range(60):
        _grow(
            path,
            [
                line
                for i in range(10)
                for line in generation("".join(pair), step * 10 + i + 1).splitlines(keepends=True)
            ],
        )
        follower.read()
    assert follower.file.size() > 2 * 1024 * 1024 // 4
    steady = follower.reads[5:]
    assert max(steady) <= 1.5 * min(steady), "the bytes of a read do not grow with the turn"
    assert max(steady) < follower.file.size() / 4


def test_a_reply_has_one_publication_identity_however_it_is_read(tmp_path: Path) -> None:
    path = tmp_path / "reply.jsonl"
    path.write_text(fixture_text("basic"))
    cold = window(RecordFile(path)).items
    follower = Follower(RecordFile(path))
    follower.read()
    again = RecordProjector(policy=POLICY, render_tool=format_tool_use, wire_id=wire_id)
    entries = EntryParser(UnreadRows()).entries(RecordFile(path).rows_after(0).rows)
    replay = again.feed(entries, tail=True, release_held=False).items

    def keys(items: list[ProjectedItem] | tuple[ProjectedItem, ...]) -> list[str]:
        return [i.key for i in items if i.item.kind == "agent_chat"]

    assert keys(cold) == keys(list(follower.shown.values())) == keys(replay)
    assert len(keys(cold)) == 1 and keys(cold)[0].startswith("claude:")


_PROVIDER_FIXTURES = FIXTURES.parents[3]
_AGY_INPUT = "agy-parent"
_CLAUDE_INPUT = "claude-parent"
_CODEX_INPUT = "cid-a2-3"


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
            sessions = home / ".codex/sessions/2026/11/12"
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
def test_parent_record_agrees_across_incremental_cold_and_historical_reads(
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
    parent.touch()
    child.parent.mkdir(parents=True, exist_ok=True)
    child.touch()
    opens = watch_record_opens(child)
    assert child.read_bytes() == b"" and opens == [str(child)]
    opens.clear()
    follower = Follower(record_file(harness, parent), harness)
    follower.projector.register(key, sent[key])
    lines = text.splitlines(keepends=True)
    for start in range(0, len(lines), 4):
        _grow(parent, lines[start : start + 4])
        follower.read()
    cold = window(record_file(harness, parent), harness=harness, sent=sent).items
    entries = entry_reader(harness, UnreadRows()).entries(follower.file.rows_after(0).rows)
    assert sum(isinstance(entry, TokenUsage) for entry in entries) == usage
    assert Counter(p.item.kind for p in cold) == {
        "inbound_chat": 1,
        "agent_code": len(tools),
        "code_output": len(tools),
        "system_marker": notices,
        "agent_chat": replies,
        **({"agent_reasoning": reasoning} if reasoning else {}),
    }
    calls = [p for p in cold if p.item.kind == "agent_code"]
    assert [p.item.source for p in calls] == tools
    assert [p.call_id for p in calls] == [p.call_id for p in cold if p.item.kind == "code_output"]
    assert _dump(list(follower.shown.values())) == _dump(list(cold))

    end = parent.stat().st_size
    _grow(parent, lines[:4])
    archive_file = record_file(harness, parent)
    if harness == "codex":
        archived = tmp_path / "parent.jsonl.zst"
        archived.write_bytes(zstandard.ZstdCompressor().compress(parent.read_bytes()))
        archive_file = ZstdRecordFile(archived)
    archive = window(archive_file, harness=harness, sent=sent, before=end).items
    assert _dump(list(archive)) == _dump(list(cold))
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


def test_codex_late_spawn_links_preserve_notice_identity_in_all_record_reads(
    tmp_path: Path,
) -> None:
    early, late, human_text = _codex_notice_rows()
    path = tmp_path / "parent.jsonl"
    path.touch()
    sent = {"human": [inbound(5, human_text)]}
    live = Follower(record_file("codex", path), "codex")
    live.projector.register("human", sent["human"])
    _grow(path, early)
    live.read()

    def markers(items: list[ProjectedItem] | tuple[ProjectedItem, ...]) -> list[ProjectedItem]:
        return sorted((p for p in items if p.item.kind == "system_marker"), key=lambda p: p.offset)

    before = markers(list(live.shown.values()))
    assert len(before) == 2 and [p.call_id for p in before] == [None, None]
    _grow(path, late[:1])
    live.read()
    assert [p.call_id for p in markers(list(live.shown.values()))] == [
        None,
        "exec-00000000-0000-7000-8000-000000000234",
    ]
    _grow(path, late[1:])
    live.read()

    cold = window(record_file("codex", path), harness="codex", sent=sent).items
    archived = tmp_path / "parent.jsonl.zst"
    archived.write_bytes(zstandard.ZstdCompressor().compress(path.read_bytes()))
    archive = window(ZstdRecordFile(archived), harness="codex", sent=sent).items
    for items in (list(live.shown.values()), cold, archive):
        after = markers(items)
        assert [p.call_id for p in after] == [
            "second-call",
            "exec-00000000-0000-7000-8000-000000000234",
        ]
        assert [(p.key, p.item.item_id, p.turn) for p in after] == [
            (p.key, p.item.item_id, p.turn) for p in before
        ]
        assert (
            after[0].item.payload.replace("second-child", "00000000-0000-7000-8000-000000000235")
            == after[1].item.payload
        )
        (human,) = [p for p in items if p.item.kind == "inbound_chat"]
        assert human.item.payload == human_text
    assert _dump(list(live.shown.values())) == _dump(list(cold)) == _dump(list(archive))
