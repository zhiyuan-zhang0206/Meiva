from __future__ import annotations

import json
from typing import TypeGuard

from base.host.boundary.untyped import object_of
from scripts.harness_lab.record_cli import verify_transcript
from scripts.harness_lab.sanitize import Sanitizer, find_leaks


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_raw_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _as_dict(value: object) -> dict[str, object]:
    assert _is_raw_dict(value)
    return {str(k): v for k, v in value.items()}


def _as_list(value: object) -> list[object]:
    assert _is_raw_list(value)
    return list(value)


def test_sanitizer_preserves_cross_file_id_and_timestamp_consistency() -> None:
    stream_raw = json.dumps(
        {
            "session_id": "aaaa1111-2222-4333-8444-555566667777",
            "message": {
                "id": "msg_01ABCDE12345",
                "content": [
                    {"type": "thinking", "thinking": "t", "signature": "raw-secret-sig"},
                    {"type": "tool_use", "id": "toolu_01XYZ98765", "name": "Bash", "input": {}},
                ],
            },
            "cwd": "/Users/sampleuser/tmp-ws",
            "timestamp": "2026-12-25T10:11:12.345Z",
            "started_at": 1767225699,
            "api_key": "sk-ant-secretvalue1234",
            "auth": "Bearer eyJhbGciOiJIUzI1NiJ9",
            "host": "dev-laptop.local",
        }
    )
    record_raw = json.dumps(
        {
            "sessionId": "aaaa1111-2222-4333-8444-555566667777",
            "message": {"id": "msg_01ABCDE12345", "tool_id": "toolu_01XYZ98765"},
            "timestamp": "2026-12-25T10:11:12.345Z",
            "started_at": 1767225699,
            "note": "ran inside /Users/sampleuser/tmp-ws on dev-laptop.local as sampleuser",
        }
    )
    forbidden = (
        "/Users/sampleuser/tmp-ws",
        "sampleuser",
        "dev-laptop.local",
        "raw-secret-sig",
        "sk-ant-secretvalue1234",
        "eyJhbGciOiJIUzI1NiJ9",
    )
    sanitizer = Sanitizer(
        replacements=(
            ("/Users/sampleuser/tmp-ws", "<WORKSPACE>"),
            ("/Users/sampleuser", "<HOME>"),
            ("sampleuser", "<USER>"),
            ("dev-laptop.local", "<HOST>"),
        )
    )
    clean_stream = _as_dict(object_of(json.loads, sanitizer.sanitize_jsonl(stream_raw).strip()))
    clean_record = _as_dict(object_of(json.loads, sanitizer.sanitize_jsonl(record_raw).strip()))
    stream_msg = _as_dict(clean_stream["message"])
    record_msg = _as_dict(clean_record["message"])
    stream_content = _as_list(stream_msg["content"])

    assert clean_stream["session_id"] == clean_record["sessionId"]
    assert stream_msg["id"] == record_msg["id"]
    assert _as_dict(stream_content[1])["id"] == record_msg["tool_id"]
    assert clean_stream["timestamp"] == clean_record["timestamp"]
    assert clean_stream["started_at"] == clean_record["started_at"]
    assert _as_dict(stream_content[0])["signature"] == "<signature>"
    assert clean_stream["cwd"] == "<WORKSPACE>"
    assert clean_stream["api_key"] == "<REDACTED_KEY>"
    assert clean_stream["auth"] == "Bearer <REDACTED_KEY>"
    assert find_leaks(json.dumps(clean_stream) + json.dumps(clean_record), forbidden) == []


def test_sanitizer_redacts_emails_and_provider_tokens() -> None:
    sanitizer = Sanitizer()
    raw = "owner=alice@example.org tok=AIzaSySyntheticToken123 oauth=ya29.fakeOAuthToken rk-123456"
    cleaned = sanitizer.sanitize_text(raw)
    assert "<EMAIL>" in cleaned
    assert cleaned.count("<REDACTED_KEY>") == 3
    assert find_leaks(cleaned, ("alice@example.org", "AIzaSy", "ya29.fake", "rk-123456")) == []


def test_find_leaks_detects_remaining_sensitive_terms_case_insensitively() -> None:
    leaks = find_leaks("path=/Users/Alice/work host=BuildBox", ("alice", "buildbox", "clean"))
    assert leaks == ["alice", "buildbox"]


def test_sanitizer_replaces_longer_paths_before_prefixes() -> None:
    sanitizer = Sanitizer(
        replacements=(
            ("/home/demo", "<HOME>"),
            ("/home/demo/project", "<WORKSPACE>"),
        )
    )
    assert sanitizer.sanitize_text("cwd=/home/demo/project/file.py") == "cwd=<WORKSPACE>/file.py"


def test_verify_transcript_catches_orphan_tool_result_and_leaks() -> None:
    orphan = json.dumps(
        {
            "isSidechain": False,
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_missing", "content": "x"}
                ],
            },
            "uuid": "10000001-0000-4000-8000-000000000099",
            "timestamp": "2026-01-01T00:00:00.000Z",
            "sessionId": "10000001-0000-4000-8000-000000000001",
            "version": "2.1.355",
            "parentUuid": None,
        }
    )
    res = verify_transcript("claude", orphan + "\n", forbidden=("toolu_missing",))
    assert not res.ok
    assert any(item.anomaly.value == "orphan_released" for item in res.blocking_anomalies)
    assert res.leaks == ("toolu_missing",)
