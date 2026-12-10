from __future__ import annotations

from pathlib import Path

from base import paths
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from ops.agent_transfer.harness_transfer import (
    apply_harness_transfer,
    claude_project_slug,
    collect_harness_transfers,
)


def _write_record(home: Path, agent_id: int, harness: str, session_id: str, cwd: str) -> None:
    FileSessionRegistry(paths.harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent_id,
            session_id=session_id,
            cwd=cwd,
            model="m",
            created_at="2026-11-01T00:00:00+00:00",
            updated_at="2026-11-01T00:00:00+00:00",
            harness=harness,
            generation=0,
        )
    )


def test_a_session_of_an_earlier_harness_moves_its_history_and_not_its_resume_state(
    tmp_path: Path,
) -> None:
    src_home, dst_home = tmp_path / "src_home", tmp_path / "dst_home"
    src_user, dst_user = tmp_path / "src_user", tmp_path / "dst_user"
    agent_id = 7301
    src_cwd = str(paths.workspace_path(src_home, agent_id))

    _write_record(src_home, agent_id, "antigravity", "agy-session", src_cwd)
    brain = src_user / ".gemini" / "antigravity-cli" / "brain" / "agy-session"
    logs = brain / ".system_generated" / "logs"
    (logs / "chunks").mkdir(parents=True)
    (brain / "scratch").mkdir()
    (logs / "transcript_full.jsonl").write_text(f'{{"cwd":"{src_cwd}"}}\n', encoding="utf-8")
    (logs / "meiva-inputs.jsonl").write_text("{}\n", encoding="utf-8")
    (logs / "chunks" / "0.bin").write_bytes(b"x" * 64)
    (brain / "scratch" / "big.bin").write_bytes(b"x" * 64)
    conversations = src_user / ".gemini" / "antigravity-cli" / "conversations"
    conversations.mkdir(parents=True)
    (conversations / "agy-session.pb").write_bytes(b"\x08\x01")

    _write_record(src_home, agent_id, "claude_code", "claude-session", src_cwd)
    claude = src_user / ".claude" / "projects" / claude_project_slug(src_cwd)
    (claude / "claude-session" / "subagents").mkdir(parents=True)
    (claude / "claude-session.jsonl").write_text('{"type":"say"}\n', encoding="utf-8")
    (claude / "claude-session" / "subagents" / "a.jsonl").write_text("{}\n", encoding="utf-8")

    carried, left_behind = collect_harness_transfers(
        home=src_home, agent_id=agent_id, current_harness="meiva", user_home=src_user
    )

    assert sorted(left_behind) == ["antigravity", "claude_code"]
    by_harness = {p.harness: p for p in carried}
    assert all(p.history_only for p in carried)
    assert sorted(f.relpath for f in by_harness["antigravity"].files) == [
        "antigravity-cli/brain/agy-session/.system_generated/logs/meiva-inputs.jsonl",
        "antigravity-cli/brain/agy-session/.system_generated/logs/transcript_full.jsonl",
    ]
    assert [f.relpath for f in by_harness["claude_code"].files] == [
        f"projects/{claude_project_slug(src_cwd)}/claude-session.jsonl"
    ]

    for payload in carried:
        apply_harness_transfer(home=dst_home, payload=payload, to_machine="dst", user_home=dst_user)
    assert FileSessionRegistry(paths.harness_sessions_dir(home=dst_home)).records(agent_id) == []
    dst_logs = dst_user / ".gemini/antigravity-cli/brain/agy-session/.system_generated/logs"
    dst_cwd = str(paths.workspace_path(dst_home, agent_id))
    assert dst_cwd in (dst_logs / "transcript_full.jsonl").read_text(encoding="utf-8")
    assert not (dst_logs / "chunks").exists()
    assert not (dst_user / ".gemini/antigravity-cli/conversations").exists()
