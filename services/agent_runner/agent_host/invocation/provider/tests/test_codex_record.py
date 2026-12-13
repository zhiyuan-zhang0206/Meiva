import json
from pathlib import Path
from uuid import UUID

import pytest
import zstandard

from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexOwnerRecord,
    CodexOwnerRecordError,
    capture_codex_record_floor,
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
    with pytest.raises(CodexOwnerRecordError, match="sealed span"):
        _ = read_codex_owner_reply(home, accepted)


@pytest.mark.parametrize("invalid", [None, "role", "provenance", "turn"])
def test_codex_linux_resume_proves_only_exact_skills_context(
    tmp_path: Path, invalid: str | None
) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    initial = json.dumps(_messages()[0]) + "\n"
    _ = path.write_text(initial, encoding="utf-8")
    floor = capture_codex_record_floor(home, _SESSION)
    start, _, *response = _messages()[1:]
    context = _row(
        "response_item",
        type="message",
        role="user" if invalid == "role" else "developer",
        content=[],
        internal_chat_message_metadata_passthrough={
            "turn_id": str(UUID(int=3)) if invalid == "turn" else _TURN,
            "content_item_kinds": ["host_skills.instructions"],
            "content_item_metadata": [
                {"provenance": {"type": "user" if invalid == "provenance" else "skills"}}
            ],
        },
    )
    appended = "".join(json.dumps(row) + "\n" for row in (start, context, *response))
    _ = path.write_text(initial + appended, encoding="utf-8")
    if invalid is not None:
        with pytest.raises(CodexOwnerRecordError, match="submitted input"):
            _ = prove_codex_owner_turn(home, _SESSION, _TURN, _KEY, floor=floor)
    else:
        accepted = prove_codex_owner_turn(home, _SESSION, _TURN, _KEY, floor=floor)
        assert read_codex_owner_reply(home, accepted) == "answer"


@pytest.mark.parametrize("invalid", [None, "mixed_user_text", "foreign_turn", "wrong_namespace"])
def test_codex_fresh_macos_native_context_and_tool_turn(
    tmp_path: Path, invalid: str | None
) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    header, start, _, _, user_input, reply, stop = _messages()
    harness = {"type": "harness", "hook": False}
    skills = {"type": "skills"}
    collaboration = {"type": "tool", "namespace": "collaboration"}
    context = [
        ("developer", ["model.base_instructions"], [harness]),
        (
            "developer",
            [
                "host_skills.instructions",
                "permissions.instructions",
                "collaboration_mode.instructions",
            ],
            [skills, harness, harness],
        ),
        ("developer", ["multi_agent.role_instructions"], [collaboration]),
        (
            "developer",
            ["multi_agent.mode_instructions"],
            [
                {"type": "tool", "namespace": "mcp"}
                if invalid == "wrong_namespace"
                else collaboration
            ],
        ),
        (
            "user",
            ["agents_md.instructions", "environments.environment_context"]
            + (["user.text"] if invalid == "mixed_user_text" else []),
            [{"type": "agents_md"}, harness]
            + ([{"type": "user"}] if invalid == "mixed_user_text" else []),
        ),
    ]
    records = [
        _row(
            "response_item",
            type="message",
            role=role,
            content=[],
            internal_chat_message_metadata_passthrough={
                "turn_id": str(UUID(int=3)) if invalid == "foreign_turn" else _TURN,
                "content_item_kinds": kinds,
                "content_item_metadata": [{"provenance": item} for item in provenances],
            },
        )
        for role, kinds, provenances in context
    ]
    tool = _row("response_item", type="custom_tool_call", call_id="shell-one", name="exec")
    output = _row("response_item", type="custom_tool_call_output", call_id="shell-one")
    rows = (header, start, *records, user_input, tool, output, reply, stop)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    if invalid is None:
        accepted = prove_codex_owner_turn(home, _SESSION, _TURN, _KEY)
        assert read_codex_owner_reply(home, accepted) == "answer"
    else:
        with pytest.raises(CodexOwnerRecordError, match="submitted input"):
            _ = prove_codex_owner_turn(home, _SESSION, _TURN, _KEY)


@pytest.mark.parametrize("additional_requirements", [False, True])
def test_codex_seal_checks_the_native_chat_developer_context(
    tmp_path: Path, additional_requirements: bool
) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    header, start, *turn = _messages()
    context = _row(
        "response_item",
        type="message",
        role="developer",
        content=[],
        internal_chat_message_metadata_passthrough={
            "turn_id": _TURN,
            "content_item_kinds": [
                "generic.developer_instructions",
                "host_skills.instructions",
                "permissions.instructions",
            ],
            "content_item_metadata": [
                {
                    "provenance": {
                        "type": "developer_instructions",
                        "from_additional_requirements": additional_requirements,
                    }
                },
                {"provenance": {"type": "skills"}},
                {"provenance": {"type": "harness", "hook": False}},
            ],
        },
    )
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in (header, start, context, *turn)))
    if additional_requirements:
        with pytest.raises(CodexOwnerRecordError, match="submitted input"):
            _ = prove_codex_owner_turn(home, _SESSION, _TURN, _KEY)
    else:
        proof = prove_codex_owner_turn(home, _SESSION, _TURN, _KEY)
        assert read_codex_owner_reply(home, proof) == "answer"


def test_codex_long_archive_reads_new_span_and_legacy_reference(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    original = "".join(json.dumps(row) + "\n" for row in _messages())
    _ = path.write_text(original, encoding="utf-8")
    before = prove_codex_owner_turn(home, _SESSION, _TURN, _KEY)
    old = CodexOwnerRecord.model_validate_json(
        before.model_dump_json(exclude={"start", "header_digest"})
    )
    another_turn, another_key = str(UUID(int=3)), "later-owner-codex-input"
    opaque = (
        json.dumps(
            {"type": "event_msg", "payload": {"type": "token_count", "padding": "x" * 1024**2}}
        )
        + "\n"
    ).encode()
    with path.open("ab") as output:
        for _ in range(17):
            _ = output.write(opaque)
    floor = capture_codex_record_floor(home, _SESSION)
    assert floor.offset > MAX_BLOCK_BYTES
    resumed = "".join(json.dumps(row) + "\n" for row in _messages()[1:])
    resumed = (
        resumed.replace(_TURN, another_turn).replace(_KEY, another_key).replace("answer", "resumed")
    )
    with path.open("a", encoding="utf-8") as output:
        _ = output.write(resumed)
    continued = prove_codex_owner_turn(home, _SESSION, another_turn, another_key, floor=floor)
    assert continued.start == floor.offset
    assert read_codex_owner_reply(home, continued) == "resumed"

    archive = path.with_suffix(".jsonl.zst")
    with path.open("rb") as raw, archive.open("wb") as compressed:
        _ = zstandard.ZstdCompressor().copy_stream(raw, compressed)
    path.unlink()
    assert read_codex_owner_reply(home, old) == "answer"
    assert read_codex_owner_reply(home, continued) == "resumed"


def test_codex_refuses_the_app_servers_unexpected_resume_path(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    rollout = home / "sessions" / "2026" / "12" / "12" / f"rollout-fixture-{_SESSION}.jsonl"
    rollout.parent.mkdir(parents=True)
    _ = rollout.write_text(json.dumps(_messages()[0]) + "\n", encoding="utf-8")
    with pytest.raises(CodexOwnerRecordError, match="a different rollout"):
        _ = capture_codex_record_floor(
            home, _SESSION, opened_rollout_path=str(home / "other.jsonl")
        )
    assert (
        capture_codex_record_floor(home, _SESSION, opened_rollout_path=str(rollout)).offset
        == rollout.stat().st_size
    )
