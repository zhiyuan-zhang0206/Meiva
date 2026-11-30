import json
from pathlib import Path

from base.agents.epochs.extent import extent_reader
from base.agents.epochs.model import RecordExtent
from base.lm.harness.registry import FileSessionRegistry, SessionRecord


def _claude_record(home: Path, agent_id: int, workspace: Path) -> SessionRecord:
    return SessionRecord(
        agent_id=agent_id,
        session_id="sess-1",
        cwd=str(workspace),
        model="claude-fable-5-2",
        created_at="2026-11-25T00:00:00+00:00",
        updated_at="2026-11-25T00:00:00+00:00",
        harness="claude_code",
        generation=1,
    )


def test_the_extent_is_the_length_of_the_record_file_the_session_record_names(
    tmp_path: Path,
) -> None:
    sessions = tmp_path / "sessions"
    claude_home = tmp_path / ".claude"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    registry = FileSessionRegistry(sessions)
    registry.save(_claude_record(tmp_path, 41, workspace))
    environ = {"HOME": str(tmp_path)}
    read = extent_reader(registry, environ)

    assert read(41, "claude_code") == RecordExtent("sess-1", 0)
    assert read(41, "codex") is None
    assert read(41, "meiva") is None
    assert read(42, "claude_code") is None

    slug = "".join(c if c.isalnum() else "-" for c in str(workspace))
    record = claude_home / "projects" / slug / "sess-1.jsonl"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"type": "user"}) + "\n", encoding="utf-8")

    assert read(41, "claude_code") == RecordExtent("sess-1", record.stat().st_size)
