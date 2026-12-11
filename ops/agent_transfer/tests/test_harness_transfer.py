# meiva:note
# Comprehensive tests for external harness transcript and session relocation
# across cross-machine workspace transfer (Claude Code, Antigravity, Codex).
#
# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
import stat
from dataclasses import replace
from functools import partial
from pathlib import Path

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from base import paths
from base.agents.epochs.session_facts import session_is_blocked
from base.db.rows import IdRow, query_one
from base.lm.harness import BackgroundItem, BackgroundKind
from base.lm.harness.base_session import SessionAuthority
from base.lm.harness.codex.tests.fake_app_server import FakeAppServer
from base.lm.harness.codex.tests.support import start as start_codex
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from ops.agent_transfer.agy_protobuf import path_to_file_uri
from ops.agent_transfer.archive_io import pack_workspace
from ops.agent_transfer.budget import WorkspaceTransferLimits
from ops.agent_transfer.harness_transfer import (
    apply_harness_transfer,
    claude_project_slug,
    collect_harness_transfers,
)
from ops.agent_transfer.local_generation import lock_workspace_generation
from ops.rpc_schemas.transfer import HarnessTransferPayload

_LIMITS = WorkspaceTransferLimits(max_files=1000, max_bytes=16 * 1024 * 1024)


def test_claude_project_slug_derivation() -> None:
    assert (
        claude_project_slug("/home/zzy/.meiva/workspaces/7180")
        == "-home-zzy--meiva-workspaces-7180"
    )
    assert (
        claude_project_slug("/Users/zhiyuanzhang/.meiva/workspaces/7042")
        == "-Users-zhiyuanzhang--meiva-workspaces-7042"
    )


def _assert_private_claude_transcript(path: Path) -> None:
    modes = [stat.S_IMODE(item.stat().st_mode) for item in (path, *list(path.parents)[:3])]
    assert modes == [0o600, 0o700, 0o700, 0o700]


def test_claude_code_transfer_collect_and_apply(tmp_path: Path) -> None:
    src_home = tmp_path / "src_home"
    dst_home = tmp_path / "dst_home"
    src_user = tmp_path / "src_user"
    dst_user = tmp_path / "dst_user"

    agent_id = 7180
    session_id = "946e042f-2b63-45e4-97a9-6c887e8c0ecf"
    src_cwd = str(paths.workspace_path(src_home, agent_id))
    dst_cwd = str(paths.workspace_path(dst_home, agent_id))

    session_file = paths.harness_sessions_dir(home=src_home) / f"{agent_id}.claude_code.json"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text(
        json.dumps(
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "cwd": src_cwd,
                "harness": "claude_code",
                "generation": 0,
                "model": "claude-sonnet-5-5",
                "resumes": 3,
                "background": [],
                "context_digests": {},
                "created_at": "2026-10-28T13:15:26+00:00",
                "updated_at": "2026-10-28T20:37:10+00:00",
            }
        ),
        encoding="utf-8",
    )

    src_slug = claude_project_slug(src_cwd)
    transcript_dir = src_user / ".claude" / "projects" / src_slug
    transcript_dir.mkdir(parents=True, exist_ok=True)
    sample_jsonl = (
        f'{{"type":"user","content":"hello","cwd":"{src_cwd}"}}\n'
        f'{{"type":"assistant","content":"hi there"}}\n'
    )
    (transcript_dir / f"{session_id}.jsonl").write_text(sample_jsonl, encoding="utf-8")

    carried, left_behind = collect_harness_transfers(
        home=src_home, agent_id=agent_id, current_harness="claude_code", user_home=src_user
    )
    assert left_behind == []
    (payload,) = carried
    assert payload.harness == "claude_code"
    assert payload.session_record["session_id"] == session_id
    assert len(payload.files) == 1
    assert payload.files[0].relpath == f"projects/{src_slug}/{session_id}.jsonl"

    apply_harness_transfer(
        home=dst_home, payload=payload, to_machine="dst_runner", user_home=dst_user
    )

    dst_session_file = paths.harness_sessions_dir(home=dst_home) / f"{agent_id}.claude_code.json"
    assert dst_session_file.is_file()
    dst_record = json.loads(dst_session_file.read_text(encoding="utf-8"))
    assert dst_record["cwd"] == dst_cwd
    assert dst_record["session_id"] == session_id
    assert dst_record["harness"] == "claude_code"

    dst_slug = claude_project_slug(dst_cwd)
    dst_transcript_file = dst_user / ".claude" / "projects" / dst_slug / f"{session_id}.jsonl"
    _assert_private_claude_transcript(dst_transcript_file)
    dst_transcript_file.chmod(0o644)
    dst_transcript_file.parent.chmod(0o755)
    apply_harness_transfer(
        home=dst_home, payload=payload, to_machine="dst_runner", user_home=dst_user
    )
    _assert_private_claude_transcript(dst_transcript_file)
    dst_content = dst_transcript_file.read_text(encoding="utf-8")
    assert dst_cwd in dst_content
    assert src_cwd not in dst_content
    assert "hi there" in dst_content


# meiva:note
# A session that moves machines leaves its CLI process behind, so the work it held is gone on the target:
# the pending list travels in the record as it stood, and the target's first session reads it back as lost
# and tells the agent once.
# meiva:link base/lm/harness/docs/background-work.md
def test_pending_background_work_travels_and_is_lost_on_the_target(tmp_path: Path) -> None:
    src_home, dst_home = tmp_path / "src_home", tmp_path / "dst_home"
    src_user, dst_user = tmp_path / "src_user", tmp_path / "dst_user"
    agent_id = 7190
    src_cwd = str(paths.workspace_path(src_home, agent_id))
    _write_record(src_home, agent_id, "claude_code", "claude-session", src_cwd)
    registry = FileSessionRegistry(paths.harness_sessions_dir(home=src_home))
    pending = BackgroundItem(BackgroundKind.CRON, "recurring cron `* * * * *`: ping", until=9e12)
    stored = registry.load(agent_id, harness="claude_code")
    assert stored is not None
    registry.save(replace(stored, background=(pending,)))
    transcripts = src_user / ".claude" / "projects" / claude_project_slug(src_cwd)
    transcripts.mkdir(parents=True)
    (transcripts / "claude-session.jsonl").write_text('{"type":"say"}\n', encoding="utf-8")

    carried, _ = collect_harness_transfers(
        home=src_home, agent_id=agent_id, current_harness="claude_code", user_home=src_user
    )
    (payload,) = carried
    apply_harness_transfer(
        home=dst_home, payload=payload, to_machine="dst_runner", user_home=dst_user
    )

    moved = FileSessionRegistry(paths.harness_sessions_dir(home=dst_home)).load(
        agent_id, harness="claude_code"
    )
    assert moved is not None and moved.background == (pending,)


def test_antigravity_transfer_collect_and_apply(tmp_path: Path) -> None:
    src_home = tmp_path / "src_home"
    dst_home = tmp_path / "dst_home"
    src_user = tmp_path / "src_user"
    dst_user = tmp_path / "dst_user"

    agent_id = 7182
    session_id = "e4477f1d-2d55-4bc8-b4af-13c86d7dd57f"
    src_cwd = str(paths.workspace_path(src_home, agent_id))
    dst_cwd = str(paths.workspace_path(dst_home, agent_id))

    session_file = paths.harness_sessions_dir(home=src_home) / f"{agent_id}.antigravity.json"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text(
        json.dumps(
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "cwd": src_cwd,
                "harness": "antigravity",
                "generation": 0,
                "model": "gemini-4-argon-low",
                "resumes": 1,
                "background": [],
                "context_digests": {},
                "created_at": "2026-10-28T13:15:32+00:00",
                "updated_at": "2026-10-28T20:33:11+00:00",
            }
        ),
        encoding="utf-8",
    )

    brain_dir = (
        src_user
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / session_id
        / ".system_generated"
        / "logs"
    )
    brain_dir.mkdir(parents=True, exist_ok=True)
    (brain_dir / "transcript.jsonl").write_text(
        f'{{"type":"USER_INPUT","content":"agy hello","cwd":"{src_cwd}"}}\n',
        encoding="utf-8",
    )
    conv_dir = src_user / ".gemini" / "antigravity-cli" / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    (conv_dir / f"{session_id}.pb").write_bytes(b"\x08\x01\x12\x04test")

    carried, left_behind = collect_harness_transfers(
        home=src_home, agent_id=agent_id, current_harness="antigravity", user_home=src_user
    )
    assert left_behind == []
    (payload,) = carried
    assert payload.harness == "antigravity"
    assert len(payload.files) >= 2

    apply_harness_transfer(
        home=dst_home, payload=payload, to_machine="dst_runner", user_home=dst_user
    )

    dst_session_file = paths.harness_sessions_dir(home=dst_home) / f"{agent_id}.antigravity.json"
    assert dst_session_file.is_file()
    dst_record = json.loads(dst_session_file.read_text(encoding="utf-8"))
    assert dst_record["cwd"] == dst_cwd
    assert dst_record["session_id"] == session_id

    dst_brain = (
        dst_user
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / session_id
        / ".system_generated"
        / "logs"
    )
    assert (dst_brain / "transcript.jsonl").is_file()
    dst_transcript = (dst_brain / "transcript.jsonl").read_text(encoding="utf-8")
    assert dst_cwd in dst_transcript
    assert (
        dst_user / ".gemini" / "antigravity-cli" / "conversations" / f"{session_id}.pb"
    ).is_file()
    assert (
        dst_user / ".gemini" / "antigravity-cli" / "conversations" / f"{session_id}.pb"
    ).read_bytes() == b"\x08\x01\x12\x04test"


def test_codex_transfer_collect_and_apply(tmp_path: Path) -> None:
    src_home = tmp_path / "src_home"
    dst_home = tmp_path / "destination-home"
    src_user = tmp_path / "src_user"
    dst_user = tmp_path / "dst_user"

    agent_id = 7181
    session_id = "01a182a6-b411-7c73-a6b1-02647427ab48"
    src_cwd = str(paths.workspace_path(src_home, agent_id))
    dst_cwd = str(paths.workspace_path(dst_home, agent_id))

    _write_record(src_home, agent_id, "codex", session_id, src_cwd)

    rollout_dir = src_user / ".codex" / "sessions" / "2026" / "10" / "28"
    rollout_dir.mkdir(parents=True, exist_ok=True)
    rollout_file = rollout_dir / f"rollout-2026-10-28T21-15-27-{session_id}.jsonl"
    rollout_file.write_text(
        f'{{"type":"session_meta","payload":{{"id":"{session_id}","cwd":"{src_cwd}"}}}}\n',
        encoding="utf-8",
    )

    sqlite_path = src_user / ".codex" / "state_5.sqlite"
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT, model TEXT)"
        )
        conn.execute(
            "INSERT INTO threads (id, rollout_path, cwd, title, model) VALUES (?, ?, ?, ?, ?)",
            (session_id, str(rollout_file), src_cwd, "Test Thread", "gpt-6-astra"),
        )
        conn.commit()

    (src_user / ".codex" / "session_index.jsonl").write_text(
        f'{{"id":"{session_id}","thread_name":"Test Thread","updated_at":"2026-10-28T20:33:10Z"}}\n',
        encoding="utf-8",
    )

    dst_sqlite_path = dst_user / ".codex" / "state_5.sqlite"
    dst_sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(dst_sqlite_path) as conn:
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT, model TEXT)"
        )
        conn.commit()

    dst_index_path = dst_user / ".codex" / "session_index.jsonl"
    unrelated_index = '{"id":"different-thread","thread_name":"Other thread"}'
    stale_index = f'{{"id":"{session_id}","thread_name":"Stale title"}}'
    _ = dst_index_path.write_text(f"{unrelated_index}\n{stale_index}\n", encoding="utf-8")
    _seed_codex_projection(src_user, [(session_id, rollout_file.stat().st_size)])
    _seed_codex_projection(dst_user, [("different-thread", 99)])

    carried, left_behind = collect_harness_transfers(
        home=src_home, agent_id=agent_id, current_harness="codex", user_home=src_user
    )
    assert left_behind == []
    (payload,) = carried
    assert payload.harness == "codex"
    assert "thread_row" in payload.extra

    apply_harness_transfer(
        home=dst_home, payload=payload, to_machine="dst_runner", user_home=dst_user
    )

    dst_record = FileSessionRegistry(paths.harness_sessions_dir(home=dst_home)).load(
        agent_id, harness="codex"
    )
    assert dst_record is not None and dst_record.cwd == dst_cwd

    target_rollout = dst_user / ".codex" / rollout_file.relative_to(src_user / ".codex")
    with sqlite3.connect(dst_sqlite_path) as conn:
        assert conn.execute(
            "SELECT id, rollout_path, cwd, title FROM threads WHERE id = ?", (session_id,)
        ).fetchone() == (session_id, str(target_rollout), dst_cwd, "Test Thread")
    assert dst_cwd in target_rollout.read_text(encoding="utf-8")

    apply_harness_transfer(home=dst_home, payload=payload, user_home=dst_user)
    dst_index = dst_index_path.read_text(encoding="utf-8").splitlines()
    assert dst_index == [
        unrelated_index,
        (src_user / ".codex" / "session_index.jsonl").read_text(encoding="utf-8").strip(),
    ]
    with sqlite3.connect(dst_user / ".codex" / "thread_history_1.sqlite") as conn:
        assert conn.execute(
            "SELECT thread_id, next_rollout_byte_offset FROM thread_history_projection_state "
            "ORDER BY thread_id"
        ).fetchall() == [(session_id, target_rollout.stat().st_size), ("different-thread", 99)]

    _assert_codex_requires_declared_store(tmp_path, agent_id, payload)
    _assert_codex_index_lock(dst_home, dst_user, payload)
    _assert_codex_refuses_foreign_history_row(dst_home, dst_user, payload)


async def test_transferred_blocked_codex_session_opens_a_fresh_thread(
    tmp_path: Path, db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool
) -> None:
    source_home, target_home = tmp_path / "source-home", tmp_path / "target-home"
    source_user, target_user = tmp_path / "source-user", tmp_path / "target-user"
    with db_conn.transaction():
        row = query_one(db_conn, IdRow, "INSERT INTO agents DEFAULT VALUES RETURNING id")
        assert row is not None
        agent = row.id
    original = "01a182a6-b411-7c73-a6b1-02647427ab48"
    replacement = "01a182a6-b411-7c73-a6b1-02647427ab49"
    cwd = str(paths.workspace_path(source_home, agent))
    _write_record(source_home, agent, "codex", original, cwd)
    source = FileSessionRegistry(paths.harness_sessions_dir(home=source_home))
    record = source.load(agent, harness="codex")
    assert record is not None
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO runtime_harness_session_facts "
            "(agent_id,harness,session_id,created_epoch,blocked_epoch) VALUES (%s,'codex',%s,2,3)",
            (agent, original),
        )
    rollout = (
        source_user
        / ".codex"
        / "sessions"
        / "2026"
        / "10"
        / "28"
        / f"rollout-2026-10-28T21-15-27-{original}.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    _ = rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": original, "cwd": cwd}}) + "\n"
    )
    (payloads, left_behind) = collect_harness_transfers(
        home=source_home, agent_id=agent, current_harness="codex", user_home=source_user
    )
    assert not left_behind
    [payload] = payloads
    apply_harness_transfer(
        home=target_home, payload=payload, to_machine="target", user_home=target_user
    )
    target = FileSessionRegistry(paths.harness_sessions_dir(home=target_home))
    moved = target.load(agent, harness="codex")
    assert moved is not None and moved.session_id == original
    assert (
        json.loads(target.path(agent, "codex").read_bytes()).keys()
        == json.loads(source.path(agent, "codex").read_bytes()).keys()
    )
    created: list[str] = []

    async def record_creation(session: str, _epoch: int | None) -> None:
        created.append(session)

    authority = SessionAuthority(
        partial(session_is_blocked, aops_pool, agent, "codex"), record_creation
    )
    engine = await start_codex(
        target_user,
        server=FakeAppServer(thread_id=replacement),
        agent_id=agent,
        registry=target,
        authority=authority,
    )
    try:
        assert "thread/start" in engine.server.methods()
        assert "thread/resume" not in engine.server.methods()
        fresh = target.load(agent, harness="codex")
        assert fresh is not None and fresh.session_id == replacement
        assert created == [replacement]
        assert await session_is_blocked(aops_pool, agent, "codex", original)
    finally:
        await engine.stop()


def _seed_codex_projection(home: Path, rows: list[tuple[str, int]]) -> None:
    with sqlite3.connect(home / ".codex" / "thread_history_1.sqlite") as conn:
        _ = conn.execute(
            "CREATE TABLE thread_history_projection_state ("
            "thread_id TEXT PRIMARY KEY, next_rollout_byte_offset INTEGER NOT NULL)"
        )
        _ = conn.executemany("INSERT INTO thread_history_projection_state VALUES (?, ?)", rows)


def _assert_codex_requires_declared_store(
    tmp_path: Path, agent_id: int, payload: HarnessTransferPayload
) -> None:
    home = tmp_path / "empty"
    with pytest.raises(ValueError, match=r"Codex.*state_5\.sqlite"):
        apply_harness_transfer(home=home, payload=payload, user_home=tmp_path / "missing")
    assert (
        FileSessionRegistry(paths.harness_sessions_dir(home=home)).load(agent_id, harness="codex")
        is None
    )


def _assert_codex_index_lock(home: Path, user_home: Path, payload: HarnessTransferPayload) -> None:
    lock = user_home / ".codex" / "session_index.jsonl.lock"
    with lock.open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        with pytest.raises(ValueError, match="Cannot restore Codex session"):
            apply_harness_transfer(home=home, payload=payload, user_home=user_home)


def _assert_codex_refuses_foreign_history_row(
    home: Path, user_home: Path, payload: HarnessTransferPayload
) -> None:
    path = user_home / ".codex" / "thread_history_1.sqlite"
    mixed = payload.model_copy(
        update={
            "extra": {
                **payload.extra,
                "thread_history": {
                    "thread_history_projection_state": [
                        {"thread_id": "different-thread", "next_rollout_byte_offset": 123}
                    ]
                },
            }
        }
    )
    with pytest.raises(ValueError, match="belongs to another thread"):
        apply_harness_transfer(home=home, payload=mixed, user_home=user_home)
    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT next_rollout_byte_offset FROM thread_history_projection_state "
            "WHERE thread_id = ?",
            ("different-thread",),
        ).fetchone() == (99,)


def test_bundle_pack_and_activate_with_harness_transfer(tmp_path: Path) -> None:
    src_home = tmp_path / "source-home"
    dst_home = tmp_path / "target-home"
    src_user = tmp_path / "source-user"
    dst_user = tmp_path / "target-user"

    agent_id = 4242
    session_id = "sess-transfer-e2e"
    src_ws = paths.workspace_path(src_home, agent_id)
    src_ws.mkdir(parents=True)
    (src_ws / "code.py").write_text("print('hello')\n", encoding="utf-8")

    session_file = paths.harness_sessions_dir(home=src_home) / f"{agent_id}.claude_code.json"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text(
        json.dumps(
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "cwd": str(src_ws),
                "harness": "claude_code",
                "generation": 0,
                "model": "claude-sonnet-5-5",
                "resumes": 0,
                "background": [],
                "context_digests": {},
                "created_at": "2026-11-01T00:00:00Z",
                "updated_at": "2026-11-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    src_slug = claude_project_slug(str(src_ws))
    src_transcript_dir = src_user / ".claude" / "projects" / src_slug
    src_transcript_dir.mkdir(parents=True, exist_ok=True)
    (src_transcript_dir / f"{session_id}.jsonl").write_text(
        f'{{"type":"say","cwd":"{src_ws}"}}\n', encoding="utf-8"
    )

    harness_payloads, _ = collect_harness_transfers(
        home=src_home, agent_id=agent_id, current_harness="claude_code", user_home=src_user
    )
    assert len(harness_payloads) == 1

    manifest, bundle = pack_workspace(
        home=src_home,
        agent_id=agent_id,
        transfer_id="11" * 16,
        source_machine="box-a",
        killed_shell_sessions=[],
        limits=_LIMITS,
        harness_transfers=harness_payloads,
    )
    assert len(manifest.harness_transfers) == 1

    digest = hashlib.sha256(bundle).hexdigest()
    with lock_workspace_generation(home=dst_home, agent_id=agent_id) as local:
        _ = local.stage("11" * 16, bundle, digest=digest, limits=_LIMITS)
        local.begin_promotion("11" * 16, expected_generation=None)
        activated = local.promote("11" * 16, digest=digest, limits=_LIMITS)
        assert activated.files_count == 1
        payload = activated.harness_transfers[0]
        apply_harness_transfer(
            home=dst_home,
            payload=payload,
            to_machine="box-b",
            user_home=dst_user,
        )
        local.record_harness("11" * 16, payload.harness)
        local.mark_ready("11" * 16)

    dst_ws = paths.workspace_path(dst_home, agent_id)
    assert (dst_ws / "code.py").read_text(encoding="utf-8") == "print('hello')\n"

    dst_session = paths.harness_sessions_dir(home=dst_home) / f"{agent_id}.claude_code.json"
    assert dst_session.is_file()
    record = json.loads(dst_session.read_text(encoding="utf-8"))
    assert record["cwd"] == str(dst_ws)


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


# meiva:note
# An agent with a session on several harnesses moves with every session whose transcript can be
# carried; one that cannot (here a Codex record with no transcript on disk, and a record of a
# harness with no collector) is named, stays on the source, and is not copied to the target.
# meiva:link gateway/agents/docs/agent-transfer.md
def test_every_harness_with_a_transcript_moves_and_the_rest_is_named(tmp_path: Path) -> None:
    src_home, dst_home = tmp_path / "src_home", tmp_path / "dst_home"
    src_user, dst_user = tmp_path / "src_user", tmp_path / "dst_user"
    agent_id = 7300
    src_cwd = str(paths.workspace_path(src_home, agent_id))

    _write_record(src_home, agent_id, "claude_code", "claude-session", src_cwd)
    transcripts = src_user / ".claude" / "projects" / claude_project_slug(src_cwd)
    transcripts.mkdir(parents=True)
    (transcripts / "claude-session.jsonl").write_text('{"type":"say"}\n', encoding="utf-8")
    logs = src_user / ".gemini/antigravity-cli/brain/agy-session/.system_generated/logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text("{}\n", encoding="utf-8")
    _write_record(src_home, agent_id, "antigravity", "agy-session", src_cwd)
    _write_record(src_home, agent_id, "codex", "codex-thread-without-transcript", src_cwd)
    _write_record(src_home, agent_id, "meiva", "not-a-cli-session", src_cwd)

    carried, left_behind = collect_harness_transfers(
        home=src_home, agent_id=agent_id, current_harness="claude_code", user_home=src_user
    )

    assert sorted(p.harness for p in carried) == ["antigravity", "claude_code"]
    assert sorted(left_behind) == ["antigravity", "codex", "meiva"]
    assert {p.harness: p.history_only for p in carried} == {
        "antigravity": True,
        "claude_code": False,
    }

    for payload in carried:
        apply_harness_transfer(home=dst_home, payload=payload, to_machine="dst", user_home=dst_user)
    dst = FileSessionRegistry(paths.harness_sessions_dir(home=dst_home))
    assert sorted(r.harness for r in dst.records(agent_id)) == ["claude_code"]
    assert (
        dst_user
        / ".gemini/antigravity-cli/brain/agy-session/.system_generated/logs/transcript_full.jsonl"
    ).is_file()

    src = FileSessionRegistry(paths.harness_sessions_dir(home=src_home))
    src.delete_harnesses(agent_id, [p.harness for p in carried if not p.history_only])
    assert sorted(r.harness for r in src.records(agent_id)) == ["antigravity", "codex", "meiva"]


def _pb_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _pb_len(field_num: int, payload: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(payload)) + payload


def _pb_str(field_num: int, text: str) -> bytes:
    return _pb_len(field_num, text.encode("utf-8"))


def _build_agy_meta_blob(uri: str, session_id: str) -> bytes:
    return (
        _pb_len(1, _pb_str(1, uri) + _pb_str(2, f"{uri}/subrepo"))
        + _pb_str(6, session_id)
        + _pb_str(7, uri)
        + _pb_str(18, "default-cli-project")
    )


def _seed_agy_wal_db(db_path: Path, meta_blob: bytes) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    _ = conn.execute("PRAGMA journal_mode=WAL")
    _ = conn.execute("PRAGMA wal_autocheckpoint=0")
    _ = conn.execute("CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY, data BLOB)")
    _ = conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_payload BLOB)")
    _ = conn.execute(
        "INSERT INTO trajectory_metadata_blob (id, data) VALUES (?, ?)",
        ("main", meta_blob),
    )
    _ = conn.execute(
        "INSERT INTO steps (idx, step_payload) VALUES (?, ?)", (0, b"wal-step-payload")
    )
    conn.commit()
    return conn


def _seed_agy_summary_db(summary_db: Path, session_id: str, uri: str, meta_blob: bytes) -> None:
    summary_blob = _pb_str(4, "traj-1") + _pb_len(9, _pb_str(1, uri)) + _pb_len(17, meta_blob)
    with sqlite3.connect(summary_db) as sconn:
        _ = sconn.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, workspace_uris TEXT NOT NULL, raw_summary BLOB)"
        )
        _ = sconn.execute(
            "INSERT INTO conversation_summaries (conversation_id, workspace_uris, raw_summary) "
            "VALUES (?, ?, ?)",
            (session_id, json.dumps([uri]), summary_blob),
        )
        sconn.commit()


def _assert_rewritten_agy_target(
    dst_agy: Path,
    dst_summary_db: Path,
    *,
    session_id: str,
    dst_cwd: str,
    dst_uri: str,
) -> None:
    expected_meta = _build_agy_meta_blob(dst_uri, session_id)
    dst_db = dst_agy / "conversations" / f"{session_id}.db"
    assert dst_db.is_file()
    assert not (dst_agy / "conversations" / f"{session_id}.db-shm").exists()
    with sqlite3.connect(dst_db) as dconn:
        new_meta = dconn.execute(
            "SELECT data FROM trajectory_metadata_blob WHERE id = 'main'"
        ).fetchone()[0]
        step_row = dconn.execute("SELECT step_payload FROM steps WHERE idx = 0").fetchone()
    assert step_row == (b"wal-step-payload",)
    assert new_meta == expected_meta
    assert (dst_agy / "conversations" / f"{session_id}.pb").read_bytes() == (
        _pb_str(2, session_id) + _pb_len(6, expected_meta)
    )
    with sqlite3.connect(dst_summary_db) as sconn:
        ws_json, new_raw_summary = sconn.execute(
            "SELECT workspace_uris, raw_summary FROM conversation_summaries WHERE conversation_id = ?",
            (session_id,),
        ).fetchone()
    assert json.loads(ws_json) == [dst_uri]
    assert new_raw_summary == (
        _pb_str(4, "traj-1") + _pb_len(9, _pb_str(1, dst_uri)) + _pb_len(17, expected_meta)
    )
    dst_jsonl = (
        dst_agy / "brain" / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    ).read_text(encoding="utf-8")
    assert json.loads(dst_jsonl.strip()) == {"workspaceUris": [dst_uri], "cwd": dst_cwd}


# meiva:note
# Regression for #7528 / #7507: cross-machine transfer between hosts with different-length user
# home paths must rewrite Antigravity's persisted SQLite `trajectory_metadata_blob` (and any
# pre-existing target `conversation_summaries.db` row) with recomputed protobuf varint lengths,
# snapshot WAL frames into a single portable `.db` without carrying `.db-shm`, and also rewrite
# legacy `.pb` trajectory metadata when present.
# meiva:link gateway/agents/docs/agent-transfer.md
def test_antigravity_transfer_rewrites_sqlite_metadata_and_summary_across_different_length_homes(
    tmp_path: Path,
) -> None:
    src_user = tmp_path / "alice"
    dst_user = tmp_path / "bob_much_longer_home"
    src_home, dst_home = src_user / ".meiva", dst_user / ".meiva"
    agent_id = 7507
    session_id = "3880748b-ba0c-49f9-b21c-f8a82ca7bf91"
    src_cwd = str(paths.workspace_path(src_home, agent_id))
    dst_cwd = str(paths.workspace_path(dst_home, agent_id))
    assert len(src_cwd) != len(dst_cwd)
    src_uri, dst_uri = path_to_file_uri(src_cwd), path_to_file_uri(dst_cwd)

    _write_record(src_home, agent_id, "antigravity", session_id, src_cwd)
    src_agy = src_user / ".gemini" / "antigravity-cli"
    conv_dir = src_agy / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    brain_logs = src_agy / "brain" / session_id / ".system_generated" / "logs"
    brain_logs.mkdir(parents=True, exist_ok=True)
    _ = (brain_logs / "transcript.jsonl").write_text(
        json.dumps({"workspaceUris": [src_uri], "cwd": src_cwd}) + "\n", encoding="utf-8"
    )

    src_meta = _build_agy_meta_blob(src_uri, session_id)
    wal_conn = _seed_agy_wal_db(conv_dir / f"{session_id}.db", src_meta)
    assert (conv_dir / f"{session_id}.db-wal").is_file()
    _ = (conv_dir / f"{session_id}.pb").write_bytes(_pb_str(2, session_id) + _pb_len(6, src_meta))

    dst_agy = dst_user / ".gemini" / "antigravity-cli"
    dst_agy.mkdir(parents=True, exist_ok=True)
    dst_summary_db = dst_agy / "conversation_summaries.db"
    _seed_agy_summary_db(dst_summary_db, session_id, src_uri, src_meta)

    carried, left_behind = collect_harness_transfers(
        home=src_home, agent_id=agent_id, current_harness="antigravity", user_home=src_user
    )
    wal_conn.close()

    assert left_behind == []
    (payload,) = carried
    relpaths = {f.relpath for f in payload.files}
    assert f"antigravity-cli/conversations/{session_id}.db" in relpaths
    assert f"antigravity-cli/conversations/{session_id}.db-shm" not in relpaths
    assert f"antigravity-cli/conversations/{session_id}.db-wal" not in relpaths

    apply_harness_transfer(
        home=dst_home, payload=payload, to_machine="macbook-air", user_home=dst_user
    )
    _assert_rewritten_agy_target(
        dst_agy, dst_summary_db, session_id=session_id, dst_cwd=dst_cwd, dst_uri=dst_uri
    )
