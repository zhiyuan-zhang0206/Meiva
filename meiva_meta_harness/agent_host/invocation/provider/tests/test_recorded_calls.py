import json
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

import pytest
import zstandard

from base.lm.harness.antigravity.transcript import (
    app_record_root,
    cli_record_root,
    record_paths,
)
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.pricing import Unpriced
from base.lm.usage.reading import UsageReading
from meiva_meta_harness.agent_host.invocation.provider.records.recorded_calls import (
    CallReader,
    RecordedCall,
    RecordHome,
)

_SESSION = "0190a000-0000-7000-8000-000000009999"
_CHILD = "0190a000-0000-7000-8000-00000000c41d"
_STAMP = "2026-12-23T01:00:00+00:00"


def _append(path: Path, rows: Iterable[Mapping[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            _ = stream.write(json.dumps(row) + "\n")


def _take(reader: CallReader, home: RecordHome) -> dict[str, RecordedCall]:
    unread = reader.unread(home, _SESSION)
    reader.confirm(unread)
    return {call.call_id: call for call in unread.calls}


def _claude(message_id: str, tokens_out: int, **row: object) -> dict[str, object]:
    return {
        "type": "assistant",
        "sessionId": _SESSION,
        "isSidechain": False,
        "timestamp": _STAMP,
        "message": {
            "id": message_id,
            "model": "claude-opus-5-6",
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 30,
                "cache_creation": {"ephemeral_5m_input_tokens": 30},
                "output_tokens": tokens_out,
            },
        },
        **row,
    }


def test_claude_calls_need_no_finished_turn_and_include_sub_agents(tmp_path: Path) -> None:
    home = RecordHome("claude_code", tmp_path / "claude")
    main = project_record_path(home.provider_home, tmp_path / "work", _SESSION)
    agent = main.with_suffix("") / "subagents" / "workflows" / "w1" / "agent-a1.jsonl"
    # The turn never ends: no row carries a stop reason.
    _append(
        main,
        [
            _claude("msg_1", 5),
            _claude("msg_1", 5),
            _claude("msg_error", 9, isApiErrorMessage=True),
            _claude("msg_copied", 9, forkedFrom={"sessionId": "other"}),
            _claude("msg_foreign", 9, sessionId="other"),
        ],
    )
    # A sub-agent's first row holds the count from before its reply; the file also repeats msg_1.
    _append(
        agent,
        [
            _claude("msg_1", 5, isSidechain=True),
            _claude("msg_sub", 1, isSidechain=True),
            _claude("msg_sub", 70, isSidechain=True),
        ],
    )
    reader = CallReader()

    first = _take(reader, home)

    assert set(first) == {f"claude:{_SESSION}:msg_1", f"claude:{_SESSION}:msg_sub"}
    assert first[f"claude:{_SESSION}:msg_sub"].tokens_out == 70
    call = first[f"claude:{_SESSION}:msg_1"]
    assert call.usage == UsageReading(140, 5, cache_read=100, cache_write_5m=30)

    assert _take(reader, home) == {}
    _append(main, [_claude("msg_2", 8)])
    assert set(_take(reader, home)) == {f"claude:{_SESSION}:msg_2"}


def test_cache_writes_that_disagree_with_their_lifetimes_are_no_reading(tmp_path: Path) -> None:
    home = RecordHome("claude_code", tmp_path / "claude")
    usage = {
        "input_tokens": 100,
        "output_tokens": 10,
        "cache_creation_input_tokens": 50,
        "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 0},
    }
    row = _claude("msg_1", 10)
    row["message"] = {"id": "msg_1", "model": "claude-opus-5-6", "usage": usage}
    _append(project_record_path(home.provider_home, tmp_path / "work", _SESSION), [row])

    [call] = _take(CallReader(), home).values()

    assert isinstance(call.usage, Unpriced)
    assert call.usage.cause == "bad_usage"


def test_a_claude_session_resumed_in_another_folder_is_read_in_both(tmp_path: Path) -> None:
    home = RecordHome("claude_code", tmp_path / "claude")
    first, second = (
        project_record_path(home.provider_home, tmp_path / folder, _SESSION)
        for folder in ("first", "second")
    )
    _append(first, [_claude("msg_1", 5)])
    _append(first.with_suffix("") / "subagents" / "agent-a1.jsonl", [_claude("msg_sub", 6)])
    _append(second, [_claude("msg_1", 5), _claude("msg_2", 7)])

    calls = _take(CallReader(), home)

    assert set(calls) == {f"claude:{_SESSION}:{name}" for name in ("msg_1", "msg_2", "msg_sub")}


def test_an_unconfirmed_read_and_a_half_written_row_are_read_again(tmp_path: Path) -> None:
    home = RecordHome("claude_code", tmp_path / "claude")
    main = project_record_path(home.provider_home, tmp_path / "work", _SESSION)
    _append(main, [_claude("msg_1", 5)])
    late = json.dumps(_claude("msg_2", 6)) + "\n"
    with main.open("a", encoding="utf-8") as stream:
        _ = stream.write(late[:40])
    reader = CallReader()

    assert len(reader.unread(home, _SESSION).calls) == 1
    assert set(_take(reader, home)) == {f"claude:{_SESSION}:msg_1"}
    with main.open("a", encoding="utf-8") as stream:
        _ = stream.write(late[40:])
    assert set(_take(reader, home)) == {f"claude:{_SESSION}:msg_2"}


def _codex_usage(response: str, tokens_out: int) -> dict[str, object]:
    return {
        "type": "token_usage_record",
        "timestamp": _STAMP,
        "payload": {
            "response_id": response,
            "usage": {
                "input_tokens": 400,
                "cached_input_tokens": 300,
                "cache_write_input_tokens": 50,
                "output_tokens": tokens_out,
                "reasoning_output_tokens": 7,
            },
        },
    }


def _codex_model(model: str) -> dict[str, object]:
    return {"type": "turn_context", "payload": {"model": model}}


def test_codex_calls_follow_child_threads_and_a_moved_rollout(tmp_path: Path) -> None:
    home = RecordHome("codex", tmp_path / "codex")
    day = home.provider_home / "sessions" / "2026" / "12" / "23"
    main = day / f"rollout-2026-12-23T01-00-00-{_SESSION}.jsonl"
    child = day / f"rollout-2026-12-23T01-00-01-{_CHILD}.jsonl"
    _append(
        main,
        [
            _codex_model("gpt-6-sol"),
            _codex_usage("resp_1", 20),
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {"type": "SubAgentActivity", "agent_thread_id": _CHILD},
                },
            },
        ],
    )
    _append(child, [_codex_model("gpt-6.2-sol"), _codex_usage("resp_c1", 30)])
    reader = CallReader()

    first = _take(reader, home)

    assert {key: call.model for key, call in first.items()} == {
        f"codex:{_SESSION}:resp_1": "gpt-6-sol",
        f"codex:{_CHILD}:resp_c1": "gpt-6.2-sol",
    }
    call = first[f"codex:{_SESSION}:resp_1"]
    assert call.usage == UsageReading(400, 20, 7, cache_read=300, cache_write=50)

    # The parent gains no row while the child works on.
    _append(child, [_codex_usage("resp_c2", 31)])
    later = _take(reader, home)
    assert {key: call.model for key, call in later.items()} == {
        f"codex:{_CHILD}:resp_c2": "gpt-6.2-sol"
    }

    packed = zstandard.ZstdCompressor().compress(main.read_bytes())
    cold = main.with_name(main.name + ".zst")
    _ = cold.write_bytes(packed)
    main.unlink()
    every_call = {
        f"codex:{_SESSION}:resp_1",
        f"codex:{_CHILD}:resp_c1",
        f"codex:{_CHILD}:resp_c2",
    }
    assert set(_take(CallReader(), home)) == every_call

    archive = home.provider_home / "archived_sessions"
    archive.mkdir()
    for rollout in (cold, child):
        _ = rollout.rename(archive / rollout.name)
    assert set(_take(CallReader(), home)) == every_call


def _agy(kind: str, status: str, **row: object) -> dict[str, object]:
    return {
        "type": kind,
        "source": "MODEL",
        "status": status,
        "created_at": _STAMP,
        "input_tokens": 50,
        "cache_read_tokens": 200,
        "output_tokens": 9,
        **row,
    }


@pytest.mark.parametrize("record_root", [cli_record_root, app_record_root])
def test_antigravity_calls_include_compaction_cancelled_rows_and_sub_agents(
    tmp_path: Path, record_root: Callable[[Path], Path]
) -> None:
    home = RecordHome("antigravity", tmp_path / "home")
    main, child = (
        record_paths(record_root(home.provider_home), name)[0] for name in (_SESSION, _CHILD)
    )
    rows = [
        {"type": "USER_INPUT", "content": "a PLANNER_RESPONSE in a prompt is not a call"},
        _agy("PLANNER_RESPONSE", "DONE", model="gemini-4-neon"),
        _agy("PLANNER_RESPONSE", "CANCELED"),
        _agy("CHECKPOINT", "DONE"),
    ]
    _append(main, rows)
    _append(child, [_agy("PLANNER_RESPONSE", "DONE", model="gemini-helium")])
    descriptor = main.parent.parent / "subagents" / f"{_CHILD}.json"
    descriptor.parent.mkdir()
    _ = descriptor.write_text(json.dumps({"conversationId": _CHILD}), encoding="utf-8")

    calls = _take(CallReader(), home)

    offsets = [0]
    for row in rows:
        offsets.append(offsets[-1] + len(json.dumps(row)) + 1)
    assert {key: call.model for key, call in calls.items()} == {
        f"agy:{_SESSION}:{offsets[1]}": "gemini-4-neon",
        f"agy:{_SESSION}:{offsets[2]}": "gemini-4-neon",
        f"agy:{_SESSION}:{offsets[3]}": "gemini-4-neon",
        f"agy:{_CHILD}:0": "gemini-helium",
    }
    assert {call.usage for call in calls.values()} == {UsageReading(250, 9, cache_read=200)}
