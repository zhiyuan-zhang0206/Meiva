from __future__ import annotations

import json
from pathlib import Path

import psycopg

from base import paths
from gateway.tests.transfer.test_agent_transfer import TwoRunnerCluster, seed_transfer_agent
from gateway.tests.transfer.test_agent_transfer import two_runners as two_runners


def test_transfer_moves_the_history_of_an_earlier_harness_and_leaves_its_resume_state(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling", harness="meiva")
    ws_a = paths.workspace_path(two_runners.home_a, agent_id)
    ws_a.mkdir(parents=True)
    session_id = "dormant-agy-session"
    record = two_runners.home_a / "harness" / "sessions" / f"{agent_id}.antigravity.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps(
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "cwd": str(ws_a),
                "harness": "antigravity",
                "generation": 0,
                "model": "gemini-4-neon",
                "created_at": "2026-11-01T00:00:00Z",
                "updated_at": "2026-11-01T00:00:00Z",
                "background": [],
                "context_digests": {},
            }
        ),
        encoding="utf-8",
    )
    brain = Path("antigravity-cli") / "brain" / session_id
    source_gemini = two_runners.home_a.parent / ".gemini"
    logs = source_gemini / brain / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text('{"type":"say"}\n', encoding="utf-8")
    (source_gemini / brain / "scratch").mkdir()
    (source_gemini / brain / "scratch" / "tool-output.bin").write_bytes(b"resume only")
    conversations = source_gemini / "antigravity-cli" / "conversations"
    conversations.mkdir()
    (conversations / f"{session_id}.pb").write_bytes(b"resume only")

    resp = two_runners.client.post(
        f"/api/agents/{agent_id}/transfer",
        json={"to_machine": "runner-b", "operation_key": "dormant-antigravity"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["harnesses_not_transferred"] == ["antigravity"]
    target_gemini = two_runners.home_b.parent / ".gemini"
    transcript = target_gemini / brain / ".system_generated" / "logs" / "transcript_full.jsonl"
    assert transcript.read_text(encoding="utf-8") == '{"type":"say"}\n'
    assert not (target_gemini / brain / "scratch").exists()
    assert not (target_gemini / "antigravity-cli" / "conversations").exists()
    assert not (
        two_runners.home_b / "harness" / "sessions" / f"{agent_id}.antigravity.json"
    ).exists()
    assert record.exists()
    assert (source_gemini / brain / "scratch" / "tool-output.bin").exists()
