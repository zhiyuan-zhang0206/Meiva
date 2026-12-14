import json
from pathlib import Path
from uuid import UUID

import pytest

from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeOwnerRecordError,
    prove_owner_turn,
    read_claude_reply_with_work,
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
        "timestamp": "2026-12-14T03:00:00.000Z",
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


def test_sealed_claude_projects_only_paired_root_tools(tmp_path: Path) -> None:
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
        _row(
            "root-calls",
            input_id,
            "assistant",
            [
                _called("search", "WebSearch"),
                _called("read", "Read"),
                _called("custom", "/private/host-specific-name"),
                _called("unsettled", "Write"),
            ],
            stop="tool_use",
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
        ),
        latch,
        _row(
            "seal",
            "root-results",
            "assistant",
            [{"type": "text", "text": "Public reply"}],
            stop="end_turn",
        ),
        latch,
    )
    _ = path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    evidence = prove_owner_turn(home, workspace, _SESSION, _KEY)
    outcome = read_claude_reply_with_work(
        home, workspace, evidence, _KEY, public_text=lambda body: body
    )
    assert outcome is not None
    text, steps = outcome
    assert text == "Public reply"
    assert [step.model_dump() for step in steps] == [
        {"id": "1", "name": "Web search", "status": "completed"},
        {"id": "2", "name": "Read file", "status": "failed"},
        {"id": "3", "name": "Tool", "status": "completed"},
    ]
    assert read_claude_reply_with_work(
        home, workspace, evidence, "wrong-key", public_text=lambda body: body
    ) == (
        "Public reply",
        (),
    )
    assert (
        read_claude_reply_with_work(home, workspace, evidence, _KEY, public_text=lambda _: None)
        is None
    )
    _ = path.write_bytes(path.read_bytes().replace(b"private output", b"different data"))
    with pytest.raises(ClaudeOwnerRecordError, match="sealed span"):
        _ = read_claude_reply_with_work(
            home, workspace, evidence, _KEY, public_text=lambda body: body
        )
