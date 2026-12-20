from __future__ import annotations

import json
from pathlib import Path

import pytest

from meiva_meta_harness.harness import FileSessionRegistry, SessionRecord
from meiva_meta_harness.harness.registry import unreadable_records

HARNESS = "claude_code"


def record(
    agent_id: int = 6984,
    *,
    session_id: str = "sess-1",
    resumes: int = 0,
    harness: str = HARNESS,
    updated_at: str = "2026-10-19T08:00:00+00:00",
) -> SessionRecord:
    return SessionRecord(
        agent_id=agent_id,
        session_id=session_id,
        cwd="/workspace/agent",
        model="claude-sonnet-5-5",
        created_at="2026-10-19T08:00:00+00:00",
        updated_at=updated_at,
        harness=harness,
        resumes=resumes,
    )


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    original = record()
    registry.save(original)
    assert registry.load(6984, harness=HARNESS) == original


def test_save_replaces_the_previous_record_atomically(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    registry.save(record())
    registry.save(record(session_id="sess-2", resumes=1))
    assert registry.load(6984, harness=HARNESS) == record(session_id="sess-2", resumes=1)
    assert sorted(path.name for path in (tmp_path / "sessions").iterdir()) == [
        "6984.claude_code.json"
    ]


def test_missing_record_is_none(tmp_path: Path) -> None:
    assert FileSessionRegistry(tmp_path / "sessions").load(4242, harness=HARNESS) is None


def test_each_harness_keeps_its_own_record(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    registry.save(record(session_id="claude-session", harness="claude_code"))
    registry.save(record(session_id="codex-session", harness="codex"))
    registry.save(record(session_id="claude-session-2", harness="claude_code"))

    claude = registry.load(6984, harness="claude_code")
    codex = registry.load(6984, harness="codex")
    assert claude is not None and claude.session_id == "claude-session-2"
    assert codex is not None and codex.session_id == "codex-session"
    assert registry.load(6984, harness="antigravity") is None
    assert registry.load(6985, harness="codex") is None


def test_agent_ids_that_share_a_prefix_do_not_share_records(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    registry.save(record(agent_id=1))
    registry.save(record(agent_id=10))
    assert [r.agent_id for r in registry.records(1)] == [1]
    assert registry.delete(1) is True
    assert registry.load(10, harness=HARNESS) is not None


def test_latest_is_the_most_recently_updated_record(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    registry.save(record(harness="codex", updated_at="2026-10-20T08:00:00+00:00"))
    registry.save(record(harness="claude_code", updated_at="2026-10-21T08:00:00+00:00"))
    latest = registry.latest(6984)
    assert latest is not None and latest.harness == "claude_code"
    assert registry.latest(1) is None


def test_corrupt_record_is_refused(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    path = registry.path(6984, HARNESS)
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        registry.load(6984, harness=HARNESS)


def test_non_object_payload_is_refused(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    path = registry.path(6984, HARNESS)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps([6984, "sess-1"]), encoding="utf-8")
    with pytest.raises(TypeError):
        registry.load(6984, harness=HARNESS)


def test_a_record_without_a_harness_is_refused(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    path = registry.path(6984, HARNESS)
    path.parent.mkdir(parents=True)
    document = {
        "agent_id": 6984,
        "session_id": "x",
        "cwd": "/w",
        "model": "m",
        "created_at": "t",
        "updated_at": "t",
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="misses"):
        registry.load(6984, harness=HARNESS)


def test_delete_removes_every_harness_of_the_agent(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    registry.save(record(harness="claude_code"))
    registry.save(record(harness="codex"))
    assert registry.delete(6984) is True
    assert registry.delete(6984) is False
    assert registry.records(6984) == []


def test_non_positive_agent_id_is_refused(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    with pytest.raises(ValueError):
        registry.path(0, HARNESS)


def test_an_unusable_harness_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="lowercase identifier"):
        FileSessionRegistry(tmp_path / "sessions").path(6984, "../evil")


# meiva:note
# The single-slot layout (`<agent_id>.json`) is gone from the code: the one final migration
# converts it, and a file left in it makes a read refuse instead of looking like no session.
# meiva:link meiva_meta_harness/harness/docs/harness.md
def single_slot(root: Path, agent_id: int = 6984, **overrides: object) -> Path:
    document: dict[str, object] = {
        "agent_id": agent_id,
        "session_id": "sess-old",
        "cwd": "/workspace/agent",
        "model": "claude-sonnet-5-5",
        "created_at": "2026-10-19T08:00:00+00:00",
        "updated_at": "2026-10-19T08:00:00+00:00",
        "resumes": 2,
        "harness": "codex",
    }
    document.update(overrides)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{agent_id}.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_a_single_slot_file_makes_read_records_and_delete_refuse(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    single_slot(root)
    registry = FileSessionRegistry(root)
    with pytest.raises(ValueError, match="single-slot layout"):
        registry.load(6984, harness="codex")
    with pytest.raises(ValueError, match="single-slot layout"):
        registry.records(6984)
    with pytest.raises(ValueError, match="single-slot layout"):
        registry.delete(6984)


def test_the_record_carries_no_generation_and_a_record_carrying_it_is_refused(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    registry.save(record())

    path = registry.path(6984, HARNESS)
    payload = json.loads(path.read_text())
    assert "generation" not in payload
    payload["generation"] = 5
    path.write_text(json.dumps(payload))

    with pytest.raises(ValueError, match=r"unknown fields.*generation"):
        _ = registry.load(6984, harness=HARNESS)


def test_a_home_with_a_single_slot_record_or_an_unreadable_one_is_reported(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    assert unreadable_records(root) == []
    old = single_slot(root)
    (root / "7.codex.json").write_text(json.dumps({"agent_id": 7}), encoding="utf-8")

    problems = unreadable_records(root)

    assert len(problems) == 2
    assert f"{old}: single-slot layout" in problems
    assert any("7.codex.json" in line and "misses" in line for line in problems)

    old.unlink()
    (root / "7.codex.json").unlink()
    assert unreadable_records(root) == []


# meiva:note
# A record written while `background` and `context_digests` were still kept is refused; the final
# migration strips those keys.
def test_a_record_still_carrying_retired_fields_is_refused(
    tmp_path: Path,
) -> None:
    root = tmp_path / "sessions"
    registry = FileSessionRegistry(root)
    registry.save(record(6984))
    path = registry.path(6984, HARNESS)
    document = json.loads(path.read_text())
    document["background"] = [{"kind": "cron", "description": "ping", "until": None}]
    document["context_digests"] = {"meiva_memory.shared": "abc"}
    path.write_text(json.dumps(document))

    with pytest.raises(ValueError, match=r"unknown fields.*background.*context_digests"):
        registry.load(6984, harness=HARNESS)
    assert any("unknown fields" in line for line in unreadable_records(root))
