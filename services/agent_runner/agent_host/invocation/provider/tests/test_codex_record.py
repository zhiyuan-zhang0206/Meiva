import json
from pathlib import Path
from uuid import UUID

import pytest

from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexOwnerRecordError,
    prove_codex_owner_turn,
    read_codex_owner_reply,
)

_SESSION = str(UUID(int=1))
_TURN = str(UUID(int=2))
_KEY = "owner-codex-input"


def _row(kind: str, **payload: object) -> dict[str, object]:
    return {"type": kind, "timestamp": "2026-12-12T00:00:00Z", "payload": payload}


def _event(kind: str, **payload: object) -> dict[str, object]:
    return _row("event_msg", type=kind, **payload)


def _messages() -> tuple[dict[str, object], ...]:
    return (
        _row("session_meta", id=_SESSION),
        _event(
            "task_started",
            root_turn_id=_TURN,
            turn_id=_TURN,
            turn_attribution={
                "turn_id": _TURN,
                "root_turn_id": _TURN,
                "parent_turn_id": None,
                "turn_trigger": None,
            },
        ),
        _row(
            "response_item",
            type="message",
            role="developer",
            content=[],
            internal_chat_message_metadata_passthrough={
                "turn_id": _TURN,
                "content_item_kinds": ["host_skills.instructions", "permissions.instructions"],
                "content_item_metadata": [
                    {"provenance": {"type": "skills"}},
                    {"provenance": {"type": "harness", "hook": False}},
                ],
            },
        ),
        _row(
            "response_item",
            type="message",
            role="user",
            content=[],
            internal_chat_message_metadata_passthrough={
                "turn_id": _TURN,
                "content_item_kinds": ["environments.environment_context"],
                "content_item_metadata": [{"provenance": {"type": "harness", "hook": False}}],
            },
        ),
        _event(
            "item_completed",
            started_at_ms=1797033600000,
            completed_at_ms=1797033600001,
            turn_id=_TURN,
            thread_id=_SESSION,
            item={
                "type": "UserMessage",
                "id": "input-1",
                "client_id": _KEY,
                "content": [{"type": "text", "text": "question"}],
            },
        ),
        _event(
            "item_completed",
            started_at_ms=1797033600000,
            completed_at_ms=1797033600001,
            turn_id=_TURN,
            thread_id=_SESSION,
            item={
                "type": "AgentMessage",
                "id": "reply-1",
                "phase": "final_answer",
                "content": [{"type": "Text", "text": "answer"}],
            },
        ),
        _event("task_complete", turn_id=_TURN, root_turn_id=_TURN, last_agent_message="answer"),
    )


def test_codex_reply_proof_pins_native_input_turn_and_prefix(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    record = "".join(json.dumps(row) + "\n" for row in _messages())
    _ = path.write_text(record, encoding="utf-8")

    accepted = prove_codex_owner_turn(home, _SESSION, _TURN, _KEY)
    with pytest.raises(CodexOwnerRecordError, match="submitted input"):
        _ = prove_codex_owner_turn(home, _SESSION, _TURN, "another operation")

    _ = path.write_text(record + '{"type":"future-provider-row"}\n', encoding="utf-8")
    assert read_codex_owner_reply(home, accepted) == "answer"

    _ = path.write_text(record.replace("answer", "edited"), encoding="utf-8")
    with pytest.raises(CodexOwnerRecordError, match="sealed prefix"):
        _ = read_codex_owner_reply(home, accepted)
