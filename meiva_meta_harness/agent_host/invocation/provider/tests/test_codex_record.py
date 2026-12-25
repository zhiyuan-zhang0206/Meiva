"""Codex durable rollout attribution uses actual native input, start and terminal rows."""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.provider.records.codex_record import (
    CodexHostRecordError,
    open_rollout,
    read_codex_turn_reply,
    scan_codex_record,
)

_SESSION = str(UUID(int=1))
_TURN = str(UUID(int=2))
_KEY = "host-codex-input"
_NOW = datetime(2026, 12, 20, tzinfo=UTC)
_SAMPLE = Path(__file__).resolve().parents[5] / (
    "base/lm/harness/codex/transcript/tests/fixtures/unlisted_developer_context/rollout.jsonl"
)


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


def _write(home: Path, session: str, rows: tuple[dict[str, object], ...]) -> None:
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_a_codex_rollout_projects_native_record_reply(tmp_path: Path) -> None:
    parsed = tuple(object_of(json.loads, line) for line in _SAMPLE.read_text().splitlines())
    rows = tuple(row for row in parsed if is_object_dict(row))
    assert len(rows) == len(parsed)
    header = rows[0]
    payload = header["payload"]
    assert is_object_dict(payload)
    session = payload["id"]
    assert isinstance(session, str)
    _write(tmp_path, session, rows)
    analysis, scan = scan_codex_record(
        tmp_path, session, ("cid-basic-1",), now=_NOW, writer_alive=False
    )
    assert analysis is not None and not scan.gaps
    (turn,) = scan.turns
    assert turn.status is ProjectedTurnStatus.COMPLETED
    assert turn.input_keys == ("cid-basic-1",)
    assert read_codex_turn_reply(analysis, turn.result.provider_turn_id)


def test_codex_autonomous_turn_uses_the_same_parent_span(tmp_path: Path) -> None:
    header, start, *_, reply, terminal = _messages()
    rows = (header, start, reply, terminal)
    _write(tmp_path, _SESSION, rows)
    analysis, scan = scan_codex_record(tmp_path, _SESSION, (), now=_NOW, writer_alive=True)
    assert analysis is not None and not scan.gaps
    (turn,) = scan.turns
    assert turn.origin == "harness" and turn.input_keys == ()
    assert read_codex_turn_reply(analysis, turn.result.provider_turn_id) == "answer"

    _write(tmp_path, _SESSION, (*rows, terminal))
    _, ambiguous = scan_codex_record(tmp_path, _SESSION, (), now=_NOW, writer_alive=True)
    assert ambiguous.turns == () and len(ambiguous.gaps) == 1


def test_codex_autonomous_work_before_first_host_steer_preserves_origin(tmp_path: Path) -> None:
    header, start, *_, user, reply, terminal = _messages()
    usage = _row(
        "token_usage_record",
        turn_id=_TURN,
        root_turn_id=_TURN,
        thread_id=_SESSION,
        response_id="native-before-steer",
        usage={"input_tokens": 20, "output_tokens": 5},
    )
    _write(tmp_path, _SESSION, (header, start, usage, user, reply, terminal))
    _, scan = scan_codex_record(tmp_path, _SESSION, (_KEY,), now=_NOW, writer_alive=False)
    assert not scan.gaps
    (turn,) = scan.turns
    assert turn.origin == "harness" and turn.input_keys == (_KEY,)


@pytest.mark.parametrize("fault", ["turn", "thread", "item", "content", "other_key"])
def test_codex_conflicting_native_receipt_is_an_observable_gap(tmp_path: Path, fault: str) -> None:
    header, start, *_, user, reply, terminal = _messages()
    extra = _event(
        "item_completed",
        thread_id=str(UUID(int=3)) if fault == "thread" else _SESSION,
        turn_id=str(UUID(int=3)) if fault == "turn" else _TURN,
        item={
            "type": "UserMessage",
            "id": "other-item" if fault == "item" else "input-1",
            "client_id": "other-key" if fault == "other_key" else _KEY,
            "content": [
                {"type": "text", "text": "different" if fault == "content" else "question"}
            ],
        },
    )
    _write(tmp_path, _SESSION, (header, start, user, extra, reply, terminal))
    _, scan = scan_codex_record(tmp_path, _SESSION, (_KEY,), now=_NOW, writer_alive=True)
    assert scan.turns == ()
    [gap] = scan.gaps
    assert gap.input_keys in ((_KEY,), None)


@pytest.mark.parametrize(
    ("key", "known"),
    [
        (f"mmh-context-window:3:{_KEY}", True),
        ("mmh-context-window:3:another-input", False),
        (f"unknown:{_KEY}", False),
    ],
)
def test_a_context_refresh_is_known_by_its_key_not_by_its_text(
    tmp_path: Path, key: str, known: bool
) -> None:
    *rows, reply, terminal = _messages()
    refresh = _event(
        "item_completed",
        started_at_ms=1797033600000,
        completed_at_ms=1797033600001,
        turn_id=_TURN,
        thread_id=_SESSION,
        item={
            "type": "UserMessage",
            "id": "input-2",
            "client_id": key,
            "content": [{"type": "text", "text": "A heading no version has written"}],
        },
    )
    _write(tmp_path, _SESSION, (*rows, refresh, reply, terminal))
    _, scan = scan_codex_record(tmp_path, _SESSION, (_KEY,), now=_NOW, writer_alive=False)
    assert (len(scan.turns), len(scan.gaps)) == ((1, 0) if known else (0, 1))


def test_a_rollout_may_grow_but_not_shrink_while_it_is_read(tmp_path: Path) -> None:
    path = tmp_path / "rollout.jsonl"
    _ = path.write_bytes(b"{}\n{}\n")
    with open_rollout(path) as (stream, opened), path.open("ab") as writer:
        _ = writer.write(b"{}\n")
        writer.flush()
        assert len(stream.read(opened.st_size)) == opened.st_size
    with (
        pytest.raises(CodexHostRecordError, match="changed while reading"),
        open_rollout(path),
    ):
        _ = path.write_bytes(b"{}\n")


@pytest.mark.parametrize(("tail", "faulty"), [(b'{"type": "event_', False), (b"broken\n", True)])
def test_a_half_written_last_row_waits_and_a_broken_row_is_a_gap(
    tmp_path: Path, tail: bytes, *, faulty: bool
) -> None:
    _write(tmp_path, _SESSION, _messages())
    [path] = tmp_path.rglob("*.jsonl")
    with path.open("ab") as writer:
        _ = writer.write(tail)
    _, scan = scan_codex_record(tmp_path, _SESSION, (_KEY,), now=_NOW, writer_alive=True)
    assert (len(scan.turns), len(scan.gaps)) == ((0, 1) if faulty else (1, 0))
