from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from base.lm.harness.antigravity.tests.support import request_content
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import (
    UnreadRows,
)
from base.log.tests.log_records import loguru_records as loguru_records
from base.paths import harness_sessions_dir, workspace_dir
from ops.harness_timeline import read_harness_timeline
from ops.rpc_schemas import HarnessTimelineReadRequest, HarnessTimelineWindow

FIXTURE = (
    Path(__file__).parents[2] / "base/lm/harness/claude/transcript/tests/fixtures/basic/main.jsonl"
)
SESSION = "5914ebdf-bbec-47c8-bcd6-5a6da081f08a"


@pytest.fixture
def pool(db_url: str) -> Iterator[ConnectionPool]:
    pool: ConnectionPool = ConnectionPool(db_url, min_size=1, max_size=1)
    with pool:
        yield pool


def request_for(agent: int, **fields: object) -> HarnessTimelineReadRequest:
    base: dict[str, object] = {
        "agent_id": agent,
        "harness": "claude_code",
        "limit": 50,
        "before": None,
        "explicit_visibility": False,
        "delivery_mode": "naive",
    }
    return HarnessTimelineReadRequest.model_validate({**base, **fields})


def claude_session(tmp_path: Path, agent: int, *, write_file: bool) -> Path:
    home = tmp_path / "home"
    workspace = workspace_dir(agent, home=home)
    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            session_id=SESSION,
            cwd=str(workspace),
            model="m",
            created_at="2026-11-12T08:00:00+00:00",
            updated_at="2026-11-12T08:00:00+00:00",
            harness="claude_code",
            generation=1,
        )
    )
    if write_file:
        folder = tmp_path / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workspace))
        folder.mkdir(parents=True)
        (folder / f"{SESSION}.jsonl").write_text(FIXTURE.read_text())
    return home


def claimed_row(
    conn: psycopg.Connection,
    agent: int,
    content: str,
    key: str,
    created: str = "2026-11-12T08:56:50Z",
    claimed: str = "2026-11-12T08:56:58Z",
) -> int:
    row = conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status, created_at, claimed_at, payload) "
        "VALUES (%s, %s, 'chat', 'user', 'done', %s, %s, %s::jsonb) RETURNING id",
        (agent, content, created, claimed, f'{{"harness_input_key": "{key}"}}'),
    ).fetchone()
    conn.commit()
    assert row is not None
    return int(row[0])


def agy_record(
    tmp_path: Path,
    agent: int,
    rows: list[dict[str, object]],
    *,
    stamp: str = "2026-11-26T07:06:52Z",
) -> Path:
    home = tmp_path / "home"
    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            session_id=SESSION,
            cwd=str(tmp_path),
            model="m",
            created_at="2026-11-12T08:00:00Z",
            updated_at="2026-11-12T08:00:00Z",
            harness="antigravity",
            generation=1,
        )
    )
    record = (
        tmp_path
        / ".gemini/antigravity-cli/brain"
        / SESSION
        / ".system_generated/logs/transcript_full.jsonl"
    )
    record.parent.mkdir(parents=True)
    written = 0
    with record.open("a") as handle:
        for row in rows:
            key, text = row.get("_sent_key"), row.get("_sent_text")
            fields = {k: v for k, v in row.items() if not k.startswith("_sent")}
            if isinstance(key, str) and isinstance(text, str):
                record_sent_input(
                    inputs_path(record),
                    key=key,
                    min_offset=written,
                    text_sha256=text_sha256(text),
                    image_count=0,
                )
            line = json.dumps({"status": "DONE", "step_index": 1, "created_at": stamp, **fields})
            _ = handle.write(line + "\n")
            handle.flush()
            written += len(line.encode()) + 1
    return home


def sent_input(key: str, text: str, at: str) -> dict[str, object]:
    return {
        "type": "USER_INPUT",
        "created_at": at,
        "content": request_content(text),
        "_sent_key": key,
        "_sent_text": text,
    }


def planner_row(text: str, at: str) -> dict[str, object]:
    return {"type": "PLANNER_RESPONSE", "created_at": at, "content": text}


def inbound_chats(window: HarnessTimelineWindow) -> list[tuple[int | None, str]]:
    return [(i.inbound_id, i.payload) for i in window.items if i.kind == "inbound_chat"]


def read_agy(
    pool: ConnectionPool, agent: int, home: Path, tmp_path: Path, **fields: object
) -> HarnessTimelineWindow:
    return read_harness_timeline(
        request_for(agent, harness="antigravity", **fields),
        pool=pool,
        home=home,
        unread=UnreadRows(),
        environ={"HOME": str(tmp_path)},
    )
