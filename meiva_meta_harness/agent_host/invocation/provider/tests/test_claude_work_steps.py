import json
from pathlib import Path
from uuid import UUID

from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    load_claude_context,
    read_claude_turn_reply_blocks,
    read_claude_turn_reply_with_work,
)

_SESSION = str(UUID(int=1))
_KEY = "work-fixture-input"


def _row(
    identifier: str,
    parent: str | None,
    role: str,
    blocks: str | list[dict[str, object]],
    *,
    stop: str | None = None,
    sidechain: bool = False,
    timestamp: str = "2026-12-14T03:00:00.000Z",
) -> dict[str, object]:
    message: dict[str, object] = {"role": role, "content": blocks}
    if role == "assistant":
        message.update(id=f"message-{identifier}", stop_reason=stop)
    return {
        "uuid": identifier,
        "parentUuid": parent,
        "sessionId": _SESSION,
        "type": role,
        "isSidechain": sidechain,
        "timestamp": timestamp,
        "message": message,
    }


def _called(identifier: str, name: str) -> dict[str, object]:
    return {
        "type": "tool_use",
        "id": identifier,
        "name": name,
        "input": {"query": "private query", "path": "/private/tool/path"},
    }


def _result(identifier: str, *, error: bool = False) -> dict[str, object]:
    return {
        "type": "tool_result",
        "tool_use_id": identifier,
        "is_error": error,
        "content": "private output",
    }


def test_sealed_claude_projects_root_tools_and_hidden_notes(tmp_path: Path) -> None:
    absolute = tmp_path.resolve()
    home, workspace = absolute / "provider", absolute / "workspace"
    workspace.mkdir()
    path = project_record_path(home, workspace, _SESSION)
    path.parent.mkdir(parents=True)
    input_id = key_uuid(_KEY)
    latch = {"type": "isolation-latch", "sessionId": _SESSION, "side": "connectors"}
    rows = (
        _row("prior-call", None, "assistant", [_called("prior", "Bash")], stop="tool_use"),
        _row(input_id, "prior-call", "user", "ordinary input"),
        latch,
        _row("thinking", input_id, "assistant", [{"type": "thinking", "thinking": "Plan"}]),
        _row(
            "root-calls",
            "thinking",
            "assistant",
            [
                _called("search", "WebSearch"),
                _called("read", "Read"),
                _called("custom", "/private/host-specific-name"),
                _called("unsettled", "Write"),
            ],
            stop="tool_use",
            timestamp="2026-12-14T04:00:02+01:00",
        ),
        _row(
            "sidechain-call", "root-calls", "assistant", [_called("side", "Bash")], sidechain=True
        ),
        _row("sidechain-result", "sidechain-call", "user", [_result("side")], sidechain=True),
        latch,
        _row(
            "root-results",
            "root-calls",
            "user",
            [_result("read", error=True), _result("prior"), _result("search"), _result("custom")],
            timestamp="2026-12-14T03:00:05Z",
        ),
        latch,
        _row(
            "seal",
            "root-results",
            "assistant",
            [{"type": "text", "text": "MEIVA_HIDE_FROM_USER\nHidden note"}],
            stop="end_turn",
        ),
        latch,
    )
    _ = path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    context = load_claude_context(home, workspace, _SESSION, (_KEY,))
    assert context is not None
    outcome = read_claude_turn_reply_with_work(context, input_id, _KEY, project_reply="\n".join)
    assert outcome is not None
    text, steps = outcome
    assert text == "MEIVA_HIDE_FROM_USER\nHidden note"
    _assert_root_steps(steps)
    assert (
        read_claude_turn_reply_with_work(context, input_id, "wrong-key", project_reply="\n".join)
        is None
    )
    assert read_claude_turn_reply_with_work(
        context, input_id, _KEY, project_reply=lambda _: None
    ) == (None, steps)
    _ = path.write_bytes(path.read_bytes().replace(b"private output", b"different data"))
    assert (
        read_claude_turn_reply_with_work(context, input_id, _KEY, project_reply="\n".join)
        == outcome
    )


def _assert_root_steps(steps: tuple[TimelineItem, ...]) -> None:
    assert [step.source for step in steps if step.kind == "tool_call"] == [
        "WebSearch",
        "Read",
        "/private/host-specific-name",
        "Write",
    ]
    (thought,) = [step for step in steps if step.kind == "reasoning"]
    assert (thought.started_at, thought.ended_at) == (
        "2026-12-14T03:00:00+00:00",
        "2026-12-14T03:00:02+00:00",
    )
    outputs = [step for step in steps if step.kind == "tool_call_output"]
    assert {(step.started_at, step.ended_at) for step in outputs} == {
        ("2026-12-14T03:00:02+00:00", "2026-12-14T03:00:05+00:00"),
    }
    assert all("private output" in step.payload for step in outputs)
    assert [
        (step.payload, step.explicit_visibility)
        for step in steps
        if step.kind == "assistant_message"
    ] == [("MEIVA_HIDE_FROM_USER\nHidden note", True)]


def test_a_background_report_absorbed_mid_turn_does_not_unseal_the_turn(tmp_path: Path) -> None:
    absolute = tmp_path.resolve()
    home, workspace = absolute / "provider", absolute / "workspace"
    workspace.mkdir()
    path = project_record_path(home, workspace, _SESSION)
    path.parent.mkdir(parents=True)
    input_id = key_uuid(_KEY)
    notice = "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n"
    report = {
        "uuid": "report",
        "parentUuid": "result",
        "sessionId": _SESSION,
        "type": "attachment",
        "isSidechain": False,
        "timestamp": "2026-12-14T03:00:03.000Z",
        "attachment": {
            "type": "queued_command",
            "prompt": notice + "<summary>CI watch finished</summary>\n</task-notification>",
            "source_uuid": "cli-own-id",
            "commandMode": "task-notification",
            "origin": {"kind": "task-notification", "producer": "session-task"},
        },
    }
    rows = (
        _row(input_id, None, "user", "watch CI"),
        _row("call", input_id, "assistant", [_called("poll", "Bash")], stop="tool_use"),
        _row("result", "call", "user", [_result("poll")]),
        report,
        _row(
            "seal",
            "report",
            "assistant",
            [{"type": "text", "text": "CI is green"}],
            stop="end_turn",
        ),
    )
    _ = path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    context = load_claude_context(home, workspace, _SESSION, (_KEY,))
    assert context is not None
    assert (
        read_claude_turn_reply_with_work(context, input_id, _KEY, project_reply="\n".join)
        is not None
    )


def test_parsed_claude_context_replays_work_at_absolute_record_offsets(tmp_path: Path) -> None:
    absolute = tmp_path.resolve()
    home, workspace = absolute / "provider", absolute / "workspace"
    workspace.mkdir()
    path = project_record_path(home, workspace, _SESSION)
    path.parent.mkdir(parents=True)
    input_id = key_uuid(_KEY)
    rows = (
        _row("prior", None, "user", "prior input"),
        _row(
            "prior-seal",
            "prior",
            "assistant",
            [{"type": "text", "text": "prior answer"}],
            stop="end_turn",
        ),
        _row(input_id, "prior-seal", "user", "work input"),
        _row("work-call", input_id, "assistant", [_called("read", "Read")], stop="tool_use"),
        _row("work-result", "work-call", "user", [_result("read")]),
        _row(
            "seal",
            "work-result",
            "assistant",
            [{"type": "text", "text": "MEIVA_HIDE_FROM_USER\nworked"}],
            stop="end_turn",
        ),
    )
    _ = path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    context = load_claude_context(home, workspace, _SESSION, (_KEY,))
    assert context is not None
    outcome = read_claude_turn_reply_with_work(context, input_id, _KEY, project_reply="\n".join)
    assert outcome is not None
    text, steps = outcome
    assert text == "MEIVA_HIDE_FROM_USER\nworked"
    assert [step.source for step in steps if step.kind == "tool_call"] == ["Read"]
    assert [
        (step.payload, step.explicit_visibility)
        for step in steps
        if step.kind == "assistant_message"
    ] == [("MEIVA_HIDE_FROM_USER\nworked", True)]


def test_same_message_id_preserves_separate_text_blocks_for_reply_projection(
    tmp_path: Path,
) -> None:
    absolute = tmp_path.resolve()
    home, workspace = absolute / "provider", absolute / "workspace"
    workspace.mkdir()
    path = project_record_path(home, workspace, _SESSION)
    path.parent.mkdir(parents=True)
    input_id = key_uuid(_KEY)
    hidden_row = _row(
        "note",
        input_id,
        "assistant",
        [{"type": "text", "text": "MEIVA_HIDE_FROM_USER\nInternal note."}],
        stop="end_turn",
    )
    visible_row = _row(
        "reply",
        "note",
        "assistant",
        [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nFinal answer."}],
        stop="end_turn",
    )
    assert isinstance(hidden_row["message"], dict) and isinstance(visible_row["message"], dict)
    hidden_row["message"]["id"] = "shared-msg"
    visible_row["message"]["id"] = "shared-msg"
    rows = (_row(input_id, None, "user", "status?"), hidden_row, visible_row)
    _ = path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    context = load_claude_context(home, workspace, _SESSION, (_KEY,))
    assert context is not None
    expected = (
        "MEIVA_HIDE_FROM_USER\nInternal note.",
        "MEIVA_DISPLAY_TO_USER\nFinal answer.",
    )
    assert read_claude_turn_reply_blocks(context, input_id) == expected
    seen: list[tuple[str, ...]] = []
    outcome = read_claude_turn_reply_with_work(
        context,
        input_id,
        _KEY,
        project_reply=lambda blocks: (seen.append(blocks), blocks[-1])[1],
    )
    assert outcome is not None
    assert seen == [expected]
    assert outcome[0] == "MEIVA_DISPLAY_TO_USER\nFinal answer."
