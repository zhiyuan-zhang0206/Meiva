import json
from pathlib import Path
from uuid import UUID

import pytest
import zstandard

from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from base.lm.system_note import context_window_key, context_window_note
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexHostRecord,
    CodexHostRecordError,
    capture_codex_record_floor,
    find_codex_input_turn,
    prove_codex_host_turn,
    read_codex_host_reply,
    read_codex_input_timestamp,
    read_codex_reply_with_work,
    recover_codex_host_turn,
)

_SESSION = str(UUID(int=1))
_TURN = str(UUID(int=2))
_KEY = "host-codex-input"


def _row(kind: str, **payload: object) -> dict[str, object]:
    return {"type": kind, "timestamp": "2026-12-12T00:00:00Z", "payload": payload}


def _event(kind: str, **payload: object) -> dict[str, object]:
    return _row("event_msg", type=kind, **payload)


def _messages(*, image: bool = False) -> tuple[dict[str, object], ...]:
    input_blocks = [{"type": "text", "text": "question"}]
    if image:
        input_blocks.append({"type": "image", "url": "data:image/png;base64,YQ=="})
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
                "content": input_blocks,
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
    record = "".join(json.dumps(row) + "\n" for row in _messages(image=True))
    _ = path.write_text(record, encoding="utf-8")

    accepted = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)
    with pytest.raises(CodexHostRecordError, match="submitted input"):
        _ = prove_codex_host_turn(home, _SESSION, _TURN, "another operation")

    _ = path.write_text(record + '{"type":"future-provider-row"}\n', encoding="utf-8")
    assert read_codex_host_reply(home, accepted) == "answer"
    assert read_codex_input_timestamp(home, accepted, _KEY) == "2026-12-12T00:00:00Z"
    assert read_codex_input_timestamp(home, accepted, "another operation") is None

    _ = path.write_text(record.replace("answer", "edited"), encoding="utf-8")
    with pytest.raises(CodexHostRecordError, match="sealed span"):
        _ = read_codex_host_reply(home, accepted)


def test_codex_work_projects_anchored_and_finished_native_items(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    *head, answer, stop = _messages()
    items = (
        {"type": "Extension", "kind": "web.search", "id": "web-1", "query": "private query"},
        {
            "type": "CommandExecution",
            "id": "command-1",
            "command": ["private-command"],
            "cwd": "file:///private/workspace",
            "duration": {"secs": 0, "nanos": 5000000},
            "status": "completed",
            "exit_code": 23,
        },
    )
    events = [
        _event(
            "item_completed",
            started_at_ms=1797033600000,
            completed_at_ms=1797033600001,
            turn_id=_TURN,
            thread_id=_SESSION,
            item=item,
        )
        for item in items
    ]
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in (*head, *events, answer, stop)))
    sealed = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)
    outcome = read_codex_reply_with_work(home, sealed, _KEY, public_text=lambda body: body)
    assert outcome is not None
    text, steps = outcome
    assert text == "answer"
    assert [step.source for step in steps if step.kind == "agent_code"] == ["web_search", "command"]
    assert any("private-command" in step.payload for step in steps if step.kind == "agent_code")
    (output,) = [step for step in steps if step.kind == "code_output" and "23" in step.payload]
    assert (output.started_at, output.ended_at) == (
        "2026-12-12T00:00:00+00:00",
        "2026-12-12T00:00:00.001000+00:00",
    )
    assert (
        read_codex_reply_with_work(home, sealed, "other-key", public_text=lambda body: body) is None
    )
    assert read_codex_reply_with_work(home, sealed, _KEY, public_text=lambda _: None) == (
        None,
        steps,
    )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "wrong_client_id",
        "missing_final",
        "duplicate_final",
        "final_before_input",
        "missing_mirror",
        "duplicate_mirror",
        "unrelated_assistant_row",
        "wrong_mirror_id",
        "wrong_mirror_turn",
        "wrong_mirror_status",
        "nonempty_mirror",
        "missing_item_id",
        "input_item_id",
        "foreign_final",
        "whitespace",
        "abort",
        "cancelled",
        "error",
        "missing_stop_summary",
        "missing_stop_time",
    ],
)
def test_codex_host_proves_only_an_explicit_empty_completion(
    tmp_path: Path, fault: str | None
) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    header = _messages()[0]
    _ = path.write_text(json.dumps(header) + "\n", encoding="utf-8")
    floor = capture_codex_record_floor(home, _SESSION)
    input_key = "different-client-key" if fault == "wrong_client_id" else _KEY
    with path.open("a", encoding="utf-8") as out:
        for row in _empty_completion_rows(fault):
            _ = out.write(json.dumps(row) + "\n")

    if fault is not None:
        with pytest.raises(CodexHostRecordError):
            _ = prove_codex_host_turn(home, _SESSION, _TURN, input_key, floor=floor)
        return

    accepted = prove_codex_host_turn(home, _SESSION, _TURN, input_key, floor=floor)
    assert read_codex_host_reply(home, accepted) == ""
    with path.open("a", encoding="utf-8") as out:
        _ = out.write(json.dumps(_row("turn_context")) + "\n")
    assert read_codex_host_reply(home, accepted) == ""


def _empty_completion_rows(fault: str | None) -> list[dict[str, object]]:
    _, start, *_, user_input, _, _ = _messages()
    final = _empty_final_item(fault)
    mirror = _empty_final_mirror(fault)
    if fault == "final_before_input":
        return [start, final, mirror, user_input, _empty_completion_stop(fault)]
    rows = [start, user_input]
    if fault != "missing_final":
        rows.append(final)
    if fault != "missing_mirror":
        rows.append(mirror)
    if fault == "duplicate_final":
        rows.append(final)
    elif fault == "duplicate_mirror":
        rows.append(mirror)
    elif fault == "unrelated_assistant_row":
        rows.append(_row("response_item", type="message", role="assistant"))
    rows.append(_empty_completion_stop(fault))
    return rows


def _empty_final_item(fault: str | None) -> dict[str, object]:
    item_ids = {"missing_item_id": "", "input_item_id": "input-1"}
    return _event(
        "item_completed",
        started_at_ms=1797033600000,
        completed_at_ms=1797033600001,
        turn_id=str(UUID(int=3)) if fault == "foreign_final" else _TURN,
        thread_id=_SESSION,
        item={
            "type": "AgentMessage",
            "id": item_ids.get(fault or "", "final-1"),
            "phase": "final_answer",
            "content": [{"type": "Text", "text": " " if fault == "whitespace" else ""}],
        },
    )


def _empty_final_mirror(fault: str | None) -> dict[str, object]:
    item_ids = {"wrong_mirror_id": "foreign-id", "input_item_id": "input-1"}
    content: list[dict[str, object]] = [
        {
            "type": "output_text",
            "text": "unknown output" if fault == "nonempty_mirror" else "",
            "annotations": [],
            "logprobs": [],
        }
    ]
    return _row(
        "response_item",
        type="message",
        id=item_ids.get(fault or "", "final-1"),
        role="assistant",
        phase="final_answer",
        status="in_progress" if fault == "wrong_mirror_status" else "completed",
        content=content,
        internal_chat_message_metadata_passthrough={
            "turn_id": str(UUID(int=3)) if fault == "wrong_mirror_turn" else _TURN,
            "create_time": 1797033600.1,
            "content_item_kinds": ["unknown"],
        },
    )


def _empty_completion_stop(fault: str | None) -> dict[str, object]:
    stop = _event(
        "turn_aborted" if fault == "abort" else "task_complete",
        turn_id=_TURN,
        root_turn_id=_TURN,
        started_at=1797033600,
        completed_at=1797033601,
        duration_ms=1000,
        last_agent_message=None,
    )
    terminal = stop["payload"]
    assert isinstance(terminal, dict)
    if fault == "error":
        terminal["error"] = {"message": "provider failed"}
    elif fault == "cancelled":
        terminal["status"] = "cancelled"
    elif fault == "missing_stop_summary":
        del terminal["last_agent_message"]
    elif fault == "missing_stop_time":
        del terminal["completed_at"]
    return stop


@pytest.mark.parametrize("invalid", [None, "role", "provenance", "turn"])
def test_codex_linux_resume_ignores_developer_context_but_not_a_user_row(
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
    if invalid == "role":
        with pytest.raises(CodexHostRecordError, match="submitted input"):
            _ = prove_codex_host_turn(home, _SESSION, _TURN, _KEY, floor=floor)
    else:
        accepted = prove_codex_host_turn(home, _SESSION, _TURN, _KEY, floor=floor)
        assert read_codex_host_reply(home, accepted) == "answer"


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
    if invalid in (None, "wrong_namespace"):
        accepted = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)
        assert read_codex_host_reply(home, accepted) == "answer"
    else:
        with pytest.raises(CodexHostRecordError, match="submitted input"):
            _ = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)


@pytest.mark.parametrize("kind", ["tools.incremental_update", "tools.removed_definition"])
@pytest.mark.parametrize(
    "fault", [None, "role", "provenance", "hook", "turn", "grouped", "after_input"]
)
def test_codex_ignores_developer_tool_context_but_not_a_user_row(
    tmp_path: Path, kind: str, fault: str | None
) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    header, start, _, _, user_input, reply, stop = _messages()
    kinds = [kind]
    provenance = [
        {
            "provenance": {
                "type": "user" if fault == "provenance" else "harness",
                "hook": fault == "hook",
            }
        }
    ]
    if fault == "grouped":
        kinds.append("permissions.instructions")
        provenance.append({"provenance": {"type": "harness", "hook": False}})
    context = _row(
        "response_item",
        type="message",
        role="user" if fault == "role" else "developer",
        content=[],
        internal_chat_message_metadata_passthrough={
            "turn_id": str(UUID(int=3)) if fault == "turn" else _TURN,
            "content_item_kinds": kinds,
            "content_item_metadata": provenance,
        },
    )
    middle = (user_input, context) if fault == "after_input" else (context, user_input)
    rows = (header, start, *middle, reply, stop)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    if fault != "role":
        proof = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)
        assert read_codex_host_reply(home, proof) == "answer"
    else:
        with pytest.raises(CodexHostRecordError, match="submitted input"):
            _ = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)


@pytest.mark.parametrize("additional_requirements", [False, True])
@pytest.mark.parametrize("recommendations", ["absent", "present", "wrong_source", "missing_mode"])
def test_codex_seal_ignores_the_native_chat_developer_context(
    tmp_path: Path, additional_requirements: bool, recommendations: str
) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    header, start, *turn = _messages()
    harness = {"provenance": {"type": "harness", "hook": False}}
    extra_kinds: list[str] = []
    extra_sources: list[dict[str, dict[str, str | bool]]] = []
    if recommendations != "absent":
        if recommendations != "missing_mode":
            extra_kinds.append("collaboration_mode.instructions")
            extra_sources.append(harness)
        extra_kinds.append("plugins.recommendations")
        extra_sources.append(
            {"provenance": {"type": "skills"}} if recommendations == "wrong_source" else harness
        )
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
                *extra_kinds,
            ],
            "content_item_metadata": [
                {
                    "provenance": {
                        "type": "developer_instructions",
                        "from_additional_requirements": additional_requirements,
                    }
                },
                {"provenance": {"type": "skills"}},
                harness,
                *extra_sources,
            ],
        },
    )
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in (header, start, context, *turn)))
    proof = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)
    assert read_codex_host_reply(home, proof) == "answer"


def test_codex_long_archive_reads_new_span_and_legacy_reference(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    original = "".join(json.dumps(row) + "\n" for row in _messages())
    _ = path.write_text(original, encoding="utf-8")
    before = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)
    old = CodexHostRecord.model_validate_json(
        before.model_dump_json(exclude={"start", "header_digest"})
    )
    another_turn, another_key = str(UUID(int=3)), "later-host-codex-input"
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
    continued = prove_codex_host_turn(home, _SESSION, another_turn, another_key, floor=floor)
    assert continued.start == floor.offset
    assert read_codex_host_reply(home, continued) == "resumed"

    archive = path.with_suffix(".jsonl.zst")
    with path.open("rb") as raw, archive.open("wb") as compressed:
        _ = zstandard.ZstdCompressor().copy_stream(raw, compressed)
    path.unlink()
    assert read_codex_host_reply(home, old) == "answer"
    assert read_codex_host_reply(home, continued) == "resumed"


def test_codex_refuses_the_app_servers_unexpected_resume_path(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    rollout = home / "sessions" / "2026" / "12" / "12" / f"rollout-fixture-{_SESSION}.jsonl"
    rollout.parent.mkdir(parents=True)
    _ = rollout.write_text(json.dumps(_messages()[0]) + "\n", encoding="utf-8")
    with pytest.raises(CodexHostRecordError, match="a different rollout"):
        _ = capture_codex_record_floor(
            home, _SESSION, opened_rollout_path=str(home / "other.jsonl")
        )
    assert (
        capture_codex_record_floor(home, _SESSION, opened_rollout_path=str(rollout)).offset
        == rollout.stat().st_size
    )


@pytest.mark.parametrize("position", [1, 2, 5, 6, 7])
def test_compaction_snapshot_does_not_change_codex_host_attribution(
    tmp_path: Path, position: int
) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    rows = _messages()
    snapshot = _row("compacted", message="", replacement_history=[rows[4], rows[-2], rows[-1]])
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (*rows[:position], snapshot, *rows[position:]))
    )

    direct = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)
    recovered = recover_codex_host_turn(home, _SESSION, _TURN, _KEY)
    assert direct.end == recovered.end
    assert read_codex_host_reply(home, direct) == read_codex_host_reply(home, recovered) == "answer"


@pytest.mark.parametrize("fault", ["missing_stop", "missing_input", "foreign_stamp"])
def test_compaction_does_not_override_host_proof_failures(tmp_path: Path, fault: str) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    header, start, *context, user_input, answer, stop = _messages()
    stamp = {"turn_id": str(UUID(int=3))} if fault == "foreign_stamp" else {}
    snapshot = _row(
        "compacted", message="", replacement_history=[user_input, answer, stop], **stamp
    )
    rows = [header, start, *context, snapshot]
    if fault != "missing_input":
        rows.append(user_input)
    rows.append(answer)
    if fault != "missing_stop":
        rows.append(stop)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    with pytest.raises(CodexHostRecordError):
        _ = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)
    with pytest.raises(CodexHostRecordError):
        _ = recover_codex_host_turn(home, _SESSION, _TURN, _KEY)


def _rollout_0177_representations() -> tuple[dict[str, object], ...]:
    user = {
        "type": "message",
        "id": "msg-user-1",
        "role": "user",
        "content": [{"type": "input_text", "text": "question"}],
        "internal_chat_message_metadata_passthrough": {
            "turn_id": _TURN,
            "create_time": 1797033600.0,
            "content_item_kinds": ["user.text"],
            "content_item_metadata": [{"provenance": {"type": "user"}}],
        },
    }
    return (
        _event("user_message", turn_id=_TURN, message="question", images=[], local_images=[]),
        _row("response_item", **user),
        _row("compacted", message="", replacement_history=[user]),
        _row("world_state", full=False, state={"history": [user]}),
        _row(
            "token_usage_record",
            turn_id=_TURN,
            response_id="response-1",
            usage={"input_tokens": 12, "output_tokens": 5},
        ),
    )


def _rollout_0177_turn() -> tuple[dict[str, object], ...]:
    _, start, *context, user, reply, stop = _messages()
    return (
        _row("session_meta", id=_SESSION, cli_version="0.177.4", history_mode="paginated"),
        _event("thread_settings_applied", thread_id=_SESSION, turn_id=_TURN, model="gpt-6.3-astra"),
        start,
        _row("world_state", full=True, state={}),
        _row("turn_context", turn_id=_TURN, root_turn_id=_TURN, model="gpt-6.3-astra"),
        *context,
        _row("response_item", type="additional_tools", tools=[]),
        _row("response_item", type="configuration_update", model="gpt-6.3-astra"),
        user,
        _row("response_item", type="custom_tool_call", call_id="shell-one", name="exec"),
        _row("response_item", type="custom_tool_call_output", call_id="shell-one", output="ok"),
        *_rollout_0177_representations(),
        user,
        _event("token_count", turn_id=_TURN, info=None, rate_limits=None),
        _event("future_telemetry", turn_id=str(UUID(int=3))),
        _row("future_metadata", turn_id=_TURN),
        _row("response_item", type="future_metadata"),
        reply,
        stop,
    )


def test_codex_0177_host_verifies_and_recovers_a_compacted_rollout(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    rows = _rollout_0177_turn()
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows[:1]))
    floor = capture_codex_record_floor(home, _SESSION)
    with path.open("a", encoding="utf-8") as rollout:
        _ = rollout.writelines(json.dumps(row) + "\n" for row in rows[1:])

    direct = prove_codex_host_turn(home, _SESSION, _TURN, _KEY, floor=floor)
    recovered = recover_codex_host_turn(home, _SESSION, _TURN, _KEY)
    assert direct.start < recovered.start
    assert direct.end == recovered.end == path.stat().st_size
    for proof in (direct, recovered):
        assert read_codex_host_reply(home, proof) == "answer"
        assert read_codex_input_timestamp(home, proof, _KEY) == "2026-12-12T00:00:00Z"


@pytest.mark.parametrize("fault", ["other_turn", "other_key", "other_item", "other_content"])
def test_codex_0177_host_rejects_conflicting_submissions(tmp_path: Path, fault: str) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    rows = _rollout_0177_turn()
    extra = _event(
        "item_completed",
        thread_id=_SESSION,
        turn_id=str(UUID(int=3)) if fault == "other_turn" else _TURN,
        started_at_ms=1797033600000,
        completed_at_ms=1797033600001,
        item={
            "type": "UserMessage",
            "id": "steer-1" if fault == "other_item" else "input-1",
            "client_id": "steer-key" if fault == "other_key" else _KEY,
            "content": [
                {"type": "text", "text": "different" if fault == "other_content" else "question"}
            ],
        },
    )
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in (*rows[:-2], extra, *rows[-2:])))

    with pytest.raises(CodexHostRecordError, match="submitted input"):
        _ = prove_codex_host_turn(home, _SESSION, _TURN, _KEY)
    with pytest.raises(CodexHostRecordError, match="submitted input"):
        _ = recover_codex_host_turn(home, _SESSION, _TURN, _KEY)


@pytest.mark.parametrize("window_note", [False, True])
def test_codex_seal_requires_each_steered_receipt_in_native_order(
    tmp_path: Path, window_note: bool
) -> None:
    path = tmp_path / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    *opening, answer, stop = _messages()
    note_key = context_window_key(_KEY, 1)
    native_keys = ("second", note_key, "third") if window_note else ("second", "third")
    extras = [
        _event(
            "item_completed",
            started_at_ms=1797033600000,
            completed_at_ms=1797033600001,
            turn_id=_TURN,
            thread_id=_SESSION,
            item={
                "type": "UserMessage",
                "id": f"input-{i}",
                "client_id": key,
                "content": [
                    {
                        "type": "text",
                        "text": context_window_note(1, "Standing context.")
                        if key == note_key
                        else f"request {i}",
                    }
                ],
            },
        )
        for i, key in enumerate(native_keys, 2)
    ]
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (*opening, *extras, answer, stop))
    )
    keys = (_KEY, "second", "third")
    proof = prove_codex_host_turn(tmp_path, _SESSION, _TURN, _KEY, input_keys=keys)
    assert proof.input_keys == (_KEY, *native_keys)
    assert read_codex_host_reply(tmp_path, proof) == "answer"
    assert read_codex_input_timestamp(tmp_path, proof, "second") is not None
    for wrong in ((_KEY, "third", "second"), (_KEY, "second")):
        with pytest.raises(CodexHostRecordError):
            _ = prove_codex_host_turn(tmp_path, _SESSION, _TURN, _KEY, input_keys=wrong)


def test_startup_finds_the_provider_turn_of_a_submitted_input(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in _messages()))
    assert find_codex_input_turn(home, _SESSION, _KEY) == _TURN
    assert find_codex_input_turn(home, _SESSION, "another-input") is None
    assert find_codex_input_turn(home, str(UUID(int=9)), _KEY) is None
